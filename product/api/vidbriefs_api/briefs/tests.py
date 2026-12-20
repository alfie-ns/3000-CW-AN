from unittest.mock import Mock, patch
from xml.etree.ElementTree import ParseError

from django.contrib.auth.models import User
from django.test import TestCase
from pydantic import ValidationError
from requests import ConnectionError
from rest_framework.test import APITestCase
from typesafe_sdk import TypeSafeAPIConnectionError, TypeSafeError
from yt_dlp.utils import DownloadError
from youtube_transcript_api import (
    AgeRestricted, FetchedTranscriptSnippet, InvalidVideoId, IpBlocked, NoTranscriptFound,
    PoTokenRequired, TranscriptsDisabled, VideoUnavailable,
)

from .metadata import video_info
from .models import Video, TranscriptSegment, Part, Question
from .parts import MAX_SECONDS, MAX_WORDS, cut_parts
from .ranking import TOP, score_parts, top_parts
from .res import Answer, Point, find_quote
from .transcripts import fetch_transcript
from .views import youtube_id_from

# 1- AI-assisted: generated example code with ChatGPT for unit tests; utilised to create tests reviewed, tested and understood by me

'''
python manage.py test:

```output
fetch_transcript: Ran 3 tests in 0.002s
youtube_id_from: Ran 1 test in 0.000s
VideoView: Ran 2 tests in 0.007s
VideoView (400, 422): Ran 2 tests in 0.010s
VideoView (error codes): Ran 1 test in 0.006s

OK
Destroying test database for alias 'default'...
```

'''

# Create your tests here.

FAKE_CAPTIONS = [  # out of order, to check the model's ordering
    FetchedTranscriptSnippet(text='second line', start=4.0, duration=2.5),
    FetchedTranscriptSnippet(text='first line', start=0.5, duration=3.0),
]


# NOTE: Tests for fetch_transcript function, ensuring correct storage then handling of YouTube transcripts.

@patch('briefs.transcripts.video_info', new=lambda youtube_id: {})  # no real yt-dlp calls, lambda to return empty dict
@patch('briefs.transcripts.YouTubeTranscriptApi')  # no real YouTube calls
class FetchTranscriptTests(TestCase):

    def test_stores_each_caption_with_start_and_end(self, api): # ensures each caption's stored with the genuine start and end times
        api.return_value.fetch.return_value = FAKE_CAPTIONS
        video = fetch_transcript('abcdefghijk', 'Test video')

        segments = list(video.segments.all())
        self.assertEqual([s.text for s in segments], ['first line', 'second line'])# 
        self.assertEqual((segments[0].start, segments[0].end), (0.5, 3.5))
        self.assertEqual((segments[1].start, segments[1].end), (4.0, 6.5))

    def test_stored_video_is_not_fetched_again(self, api): # ensure non-duplicate fetch for already stored video
        api.return_value.fetch.return_value = FAKE_CAPTIONS
        fetch_transcript('abcdefghijk')
        fetch_transcript('abcdefghijk')

        api.return_value.fetch.assert_called_once()
        self.assertEqual(TranscriptSegment.objects.count(), 2)

    def test_failed_fetch_leaves_no_video_row(self, api): # ensure fetches fail properely, i.e., no 'ghost' video row is created
        api.return_value.fetch.side_effect = VideoUnavailable('xxxxxxxxxxx')

        with self.assertRaises(VideoUnavailable):
            fetch_transcript('xxxxxxxxxxx')
        self.assertFalse(Video.objects.exists())

    def test_double_tap_stores_captions_once(self, api): # second request finishes whilst the first is still fetching
        calls = []

        def fetch(youtube_id):
            calls.append(youtube_id)
            if len(calls) == 1:
                fetch_transcript(youtube_id)  # the double tap
            return FAKE_CAPTIONS

        api.return_value.fetch.side_effect = fetch
        fetch_transcript('abcdefghijk')
        self.assertEqual(TranscriptSegment.objects.count(), 2)


# NOTE: Tests for cut_parts, i.e., the parts Jev will score

def lines(count, seconds=5.0, words=10):  # evenly spaced fake caption lines
    return [FetchedTranscriptSnippet(text=' '.join(['w'] * words), start=i * seconds, duration=seconds) for i in range(count)]


@patch('briefs.transcripts.video_info', new=lambda youtube_id: {})  # no real yt-dlp calls
class CutPartsTests(TestCase):

    def test_short_video_is_one_part(self):
        self.assertEqual(len(cut_parts(lines(6))), 1)  # 30 s

    def test_parts_stay_under_both_caps(self):
        for count, words in [(40, 10), (40, 30)]:  # time-bound, then word-bound
            with self.subTest(words=words):
                for start, end, text in cut_parts(lines(count, words=words)):
                    self.assertLessEqual(end - start, MAX_SECONDS)
                    self.assertLessEqual(len(text.split()), MAX_WORDS)

    def test_no_caption_is_split_and_order_is_kept(self):
        parts = cut_parts(FAKE_CAPTIONS)  # out of order on purpose
        self.assertEqual(parts, [(0.5, 6.5, 'first line second line')])

    def test_overlapping_captions_still_close_the_part(self):  # a long line can outlast the next one
        long_then_short = [FetchedTranscriptSnippet(text='a', start=0.0, duration=65.0), FetchedTranscriptSnippet(text='b', start=2.0, duration=3.0)]
        self.assertEqual(len(cut_parts(long_then_short)), 2)

    def test_fetch_stores_parts(self):
        with patch('briefs.transcripts.YouTubeTranscriptApi') as api:
            api.return_value.fetch.return_value = lines(30)  # 150 s
            fetch_transcript('abcdefghijk')
        self.assertEqual([(p.start, p.end) for p in Part.objects.all()], [(0.0, 60.0), (60.0, 120.0), (120.0, 150.0)])

    def test_video_saved_before_parts_is_rebuilt(self):  # e.g. sent before this step existed
        video = Video.objects.create(youtube_id='abcdefghijk', title='old')
        TranscriptSegment.objects.create(video=video, start=0.0, end=5.0, text='old line')
        with patch('briefs.transcripts.YouTubeTranscriptApi') as api:
            api.return_value.fetch.return_value = lines(30)
            fetch_transcript('abcdefghijk')
        self.assertEqual((TranscriptSegment.objects.count(), Part.objects.count()), (30, 3))  # old line gone, no duplicates

    def test_rebuilt_video_takes_the_real_title(self):  # a row saved before yt-dlp
        Video.objects.create(youtube_id='abcdefghijk', title='abcdefghijk')
        with patch('briefs.transcripts.YouTubeTranscriptApi') as api, patch('briefs.transcripts.video_info', return_value={'title': 'Real title', 'duration': 150}):
            api.return_value.fetch.return_value = lines(30)
            fetch_transcript('abcdefghijk')
        self.assertEqual((Video.objects.get().title, Video.objects.get().duration), ('Real title', 150))


class YouTubeIdTests(TestCase):

    def test_link_styles(self):  # test to verify youtube_id_from correctly extracts YouTube IDs from all the different url styles
        links = {
            'abcdefghijk': 'abcdefghijk',
            'https://www.youtube.com/watch?v=abcdefghijk&t=30s': 'abcdefghijk',
            'youtube.com/watch?v=abcdefghijk': 'abcdefghijk',
            'https://m.youtube.com/watch?v=abcdefghijk': 'abcdefghijk',
            'https://music.youtube.com/watch?v=abcdefghijk': 'abcdefghijk',
            'https://youtu.be/abcdefghijk?si=xyz': 'abcdefghijk',
            'https://www.youtube.com/shorts/abcdefghijk': 'abcdefghijk',
            'https://www.youtube.com/embed/abcdefghijk': 'abcdefghijk',
            'https://www.youtube.com/live/abcdefghijk': 'abcdefghijk',
            'https://youtube.com.evil.com/watch?v=abcdefghijk': None,  # lookalike host
            'https://vimeo.com/123456': None,
            'https://youtube.com/watch?v=short': None,
            'https://www.youtube.com/watch': None,
            'https://www.youtube.com/shorts/': None,
            'https://youtu.be/': None,
            'http://[': None,
        }
        for link, expected in links.items(): # loop through each link and test it
            with self.subTest(link=link):
                self.assertEqual(youtube_id_from(link), expected)


# NOTE: Tests for POST /api/videos/, i.e., what the app gets back for each link

@patch('briefs.transcripts.video_info', new=lambda youtube_id: {})  # no real yt-dlp calls
@patch('briefs.transcripts.YouTubeTranscriptApi')  # no real YouTube calls
class VideoEndpointTests(APITestCase):

    '''
        1- init post helper method
        2- test new link with correctly ordered segments with captions returns 201 (Created)
        3- test stored video returns 200 (OK) without refetching transcript
    '''

    def post(self, body):
        return self.client.post('/api/videos/', body, format='json')

    def test_new_link_returns_201_with_ordered_segments(self, api):
        api.return_value.fetch.return_value = FAKE_CAPTIONS
        response = self.post({'url': 'https://youtu.be/abcdefghijk'})

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.data['youtube_id'], 'abcdefghijk')
        self.assertEqual([s['text'] for s in response.data['segments']], ['first line', 'second line'])
        self.assertEqual(response.data['segments'][0]['end'], 3.5)

    def test_stored_video_returns_200_without_refetch(self, api):
        api.return_value.fetch.return_value = FAKE_CAPTIONS
        self.post({'url': 'https://youtu.be/abcdefghijk'})
        response = self.post({'url': 'https://www.youtube.com/watch?v=abcdefghijk'})  # same video, other link style

        self.assertEqual(response.status_code, 200)
        api.return_value.fetch.assert_called_once()

    def test_bad_input_returns_400_without_calling_youtube(self, api): # test various bad inputs and ensure YouTube API is not called
        for body in [{'url': 'https://vimeo.com/123456'}, {'url': 'https://evil.com/watch?v=abcdefghijk'}, {'url': ''}, {}, {'url': 42}, ['not', 'a', 'dict']]:
            with self.subTest(body=body): # test each bad input individually, e.g. is url valid, and not empty
                response = self.post(body)
                self.assertEqual(response.status_code, 400)
                self.assertIn('detail', response.data)

        response = self.client.post('/api/videos/', 'not json', content_type='application/json')
        self.assertEqual(response.status_code, 400)  # DRF's own errors share the 'detail' key
        api.return_value.fetch.assert_not_called()

    def test_empty_transcript_returns_422(self, api): # ensure empty-captioned video gives 422; TODO: this might change later down the dev line, however it is difficult to find a video that is not at least auto-transcribed
        api.return_value.fetch.return_value = []
        response = self.post({'url': 'abcdefghijk'}) # mocked non-caption video

        self.assertEqual(response.status_code, 422)
        self.assertIn('detail', response.data)
        self.assertFalse(Video.objects.exists()) # ensure no video is stored when transcript is empty
        

    def test_fetch_errors_map_to_status_codes(self, api):  # each failure the app must show, never a 500
        cases = [
            (InvalidVideoId('abcdefghijk'), 400),
            (VideoUnavailable('abcdefghijk'), 404),
            (TranscriptsDisabled('abcdefghijk'), 422),
            (NoTranscriptFound('abcdefghijk', ['en'], None), 422),
            (AgeRestricted('abcdefghijk'), 422),
            (IpBlocked('abcdefghijk'), 503),
            (ConnectionError(), 503),
            (PoTokenRequired('abcdefghijk'), 502),  # falls through to the catch-all
            (ParseError(), 502),
        ]
        for error, code in cases:
            with self.subTest(error=type(error).__name__):
                api.return_value.fetch.side_effect = error
                response = self.post({'url': 'abcdefghijk'})
                self.assertEqual(response.status_code, code)
                self.assertIn('detail', response.data)
        self.assertFalse(Video.objects.exists())

    def test_new_link_takes_title_and_duration_from_yt_dlp(self, api):
        api.return_value.fetch.return_value = FAKE_CAPTIONS
        with patch('briefs.transcripts.video_info', return_value={'title': 'Real title', 'duration': 1120}):
            response = self.post({'url': 'https://youtu.be/abcdefghijk'})
        self.assertEqual(response.data['title'], 'Real title')
        self.assertEqual(response.data['duration'], 1120)

    @patch('briefs.transcripts.video_info', new=video_info)  # the real one, over the class's stand-in
    @patch('briefs.metadata.YoutubeDL')
    def test_yt_dlp_failure_keeps_the_id_as_title(self, ydl, api):
        api.return_value.fetch.return_value = FAKE_CAPTIONS
        ydl.return_value.__enter__.return_value.extract_info.side_effect = DownloadError('blocked')
        response = self.post({'url': 'https://youtu.be/abcdefghijk'})
        self.assertEqual((response.status_code, response.data['title'], response.data['duration']), (201, 'abcdefghijk', None))


# NOTE: Tests for find_quote, i.e., which words from the captions we can put in speech marks

class QuoteTests(TestCase):

    def test_keeps_the_original_caption_spelling_and_punctuation(self):
        # keep the lower-case w and straight apostrophe from the captions even if the AI writes “We can’t”
        self.assertEqual(find_quote("we can't\nstop now", 'We can’t stop'), "we can't stop")
        # keep all three full stops even though there's no space before 'Next'
        self.assertEqual(find_quote('Wait...Next step.', 'Wait...'), 'Wait...')

    def test_cannot_quote_part_of_a_number_or_compound_word(self):
        # e.g. we can quote '0.5' in full but taking the '5' on its own changes the value
        for text, quote in [('0.5', '5'), ('100,000', '100'), ('non-toxic', 'toxic'),
                            ('1.5M', '1.5'), ('2.5-inch', '2.5'), ('v2.0', '0'), ('30-40.5', '5'),
                            ('-5 degrees', '5 degrees'), ('.5 seconds', '5 seconds'), ('gpt-6.1-terra', 'gpt-6')]:
            with self.subTest(text=text):
                self.assertIsNone(find_quote(text, quote))
                self.assertEqual(find_quote(text, text), text)

    def test_repeated_words_can_overlap_an_invalid_first_match(self):
        # the first 'over' is part of 'moreover', so the second 'over' starts the quote we want
        self.assertEqual(find_quote('moreover and over and over', 'over and over'), 'over and over')
        self.assertEqual(find_quote('one-step by step by step', 'step by step'), 'step by step')


# NOTE: Tests for POST /api/videos/<youtube_id>/ask/, i.e., the AI's answer about a stored video

@patch('briefs.res.OpenAI')  # no real OpenAI calls
class AskEndpointTests(APITestCase):
    # these videos only have one or two parts, so top_parts skips Jev anyway

    def setUp(self):
        self.video = Video.objects.create(youtube_id='abcdefghijk', title='Test video')
        self.part = Part.objects.create(video=self.video, start=0.0, end=5.0, text='The first\npart is unsafe.')

    def ask(self, body, youtube_id='abcdefghijk'):
        return self.client.post(f'/api/videos/{youtube_id}/ask/', body, format='json')

    def test_answers_with_terra_at_max_effort(self, openai):
        # openai.return_value is what we'd get back from OpenAI() in res.py
        parse = openai.return_value.responses.parse
        # leave the speech marks and [ID] out of the mock to check VidBriefs adds them
        point = Point(explanation='It warns of danger.', quote='first part is unsafe', part_id=self.part.id)
        parse.return_value = Mock(status='completed', output_parsed=Answer(points=[point]))
        parse.return_value.usage.output_tokens_details.reasoning_tokens = 42
        response = self.ask({'question': 'What is it about?'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['answer'], f'It warns of danger. “first part is unsafe” [{self.part.id}]')
        self.assertEqual(response.data['points'], [{ # test that the API returns a list of individual answer points
            'explanation': 'It warns of danger.',
            'quote': 'first part is unsafe',
            'part_id': self.part.id,
            'part_start': 0.0,
            'part_end': 5.0,
        }])
        self.assertEqual(response.data['reasoning_tokens'], 42)
        sent = parse.call_args.kwargs
        self.assertIs(sent['text_format'], Answer)
        self.assertEqual((sent['model'], sent['reasoning']), ('gpt-6.1-terra', {'effort': 'max'}))
        self.assertTrue(sent['input'].startswith('Video: "Test video", 0:05 long'))
        self.assertTrue(sent['input'].endswith('Question: What is it about?'))  # the question follows the selected parts

    def test_no_evidence_needs_no_quote_and_missing_usage_is_none(self, openai):
        reply = openai.return_value.responses.parse.return_value
        # the captions say nothing about a race, so an empty list is a valid answer here
        reply.status, reply.output_parsed, reply.usage = 'completed', Answer(points=[]), None
        response = self.ask({'question': 'Who won the race?'})
        self.assertEqual((response.status_code, response.data['reasoning_tokens']), (200, None))
        self.assertEqual(response.data['answer'], 'The selected parts of the video do not answer this question.')

    def test_missing_or_incomplete_answer_returns_502(self, openai):
        reply = openai.return_value.responses.parse.return_value
        reply.status, reply.output_parsed = 'completed', None
        self.assertEqual(self.ask({'question': 'Why?'}).status_code, 502)
        # this time we did get a list back, but OpenAI didn't finish the answer
        reply.status, reply.output_parsed = 'incomplete', Answer(points=[])
        self.assertEqual(self.ask({'question': 'Why?'}).status_code, 502)

    def test_malformed_output_returns_502_without_logging_content(self, openai):
        # get a real Pydantic error as it includes the text we want kept out of the logs
        with self.assertRaises(ValidationError) as malformed:
            Answer.model_validate_json('private invalid output')
        openai.return_value.responses.parse.side_effect = malformed.exception
        with self.assertLogs('briefs.views', level='WARNING') as logs:
            response = self.ask({'question': 'Why?'})
        self.assertEqual(response.status_code, 502)
        self.assertIn('Malformed answer', logs.output[0])
        self.assertNotIn('private invalid output', logs.output[0])

    def test_explanation_allows_code_but_no_extra_quotes_or_citations(self, openai):
        reply = openai.return_value.responses.parse.return_value
        reply.status, reply.usage = 'completed', None
        # arr[0] and [] are fine, but [123] on its own looks like a part ID
        point = Point(explanation='Use arr[0] and [].', quote='first part', part_id=self.part.id)
        reply.output_parsed = Answer(points=[point])
        self.assertEqual(self.ask({'question': 'Why?'}).status_code, 200)
        for explanation in ['  ', 'An extra “quote”', 'Another source [123]']:
            with self.subTest(explanation=explanation):
                reply.output_parsed.points[0].explanation = explanation
                self.assertEqual(self.ask({'question': 'Why?'}).status_code, 502)

    def test_rejects_invented_quotes_and_wrong_part_ids(self, openai):
        other = Part.objects.create(video=self.video, start=5, end=10, text="We can't do that.")
        reply = openai.return_value.responses.parse.return_value
        reply.status = 'completed'
        # taking 'safe' from 'unsafe' or 'can' from "can't" would reverse the meaning
        for quote, part_id in [('first part', other.id), ('wrong words', self.part.id),
                               ('safe', self.part.id), (' ', self.part.id), ('first part', 999),
                               ('can', other.id), ('.', other.id)]:
            with self.subTest(quote=quote, part_id=part_id):
                point = Point(explanation='Check this.', quote=quote, part_id=part_id)
                reply.output_parsed = Answer(points=[point])
                response = self.ask({'question': 'What does it say?'})
                self.assertEqual(response.status_code, 502)
                self.assertNotIn('answer', response.data)

    def test_checks_every_quote_against_its_own_part(self, openai):
        other = Part.objects.create(video=self.video, start=5, end=10, text='Take the second path.')
        points = [
            Point(explanation='Avoid the first.', quote='first part is unsafe', part_id=self.part.id),
            Point(explanation='Use the alternative.', quote='Take the second path.', part_id=other.id),
        ]
        reply = openai.return_value.responses.parse.return_value
        reply.status, reply.usage = 'completed', None
        reply.output_parsed = Answer(points=points)
        response = self.ask({'question': 'Which path?'})
        self.assertEqual(response.data['answer'], (
            f'Avoid the first. “first part is unsafe” [{self.part.id}]\n\n'
            f'Use the alternative. “Take the second path.” [{other.id}]'
        ))
        # only change the second quote so the first one still matches
        reply.output_parsed.points[1].quote = 'Go straight ahead.'
        self.assertEqual(self.ask({'question': 'Which path?'}).status_code, 502)

    def test_bad_question_or_unknown_video_never_calls_openai(self, openai):
        for body, youtube_id, code in [({}, 'abcdefghijk', 400), ({'question': '  '}, 'abcdefghijk', 400),
                                       ({'question': 42}, 'abcdefghijk', 400), ({'question': 'Why?'}, 'zzzzzzzzzzz', 404)]:
            with self.subTest(body=body, youtube_id=youtube_id):
                response = self.ask(body, youtube_id)
                self.assertEqual(response.status_code, code)
                self.assertIn('detail', response.data)
        openai.assert_not_called()

    def test_openai_failures_map_to_status_codes(self, openai):  # never a 500
        from openai import APIConnectionError, OpenAIError
        for error, code in [(APIConnectionError(request=None), 503), (OpenAIError('no key'), 502)]:
            with self.subTest(error=type(error).__name__):
                openai.return_value.responses.parse.side_effect = error
                response = self.ask({'question': 'Why?'})
                self.assertEqual(response.status_code, code)
                self.assertIn('detail', response.data)


# NOTE: Tests for POST /api/videos/<id>/questions/, i.e., saving a question against a video

@patch('briefs.transcripts.video_info', new=lambda youtube_id: {}) # mock video_info to avoid real yt-dlp calls
@patch('briefs.transcripts.YouTubeTranscriptApi')  # no real YouTube calls
class QuestionEndpointTests(APITestCase):

    def setUp(self):
        self.user = User.objects.create_user('tester', password='not-a-real-password')

    def ask(self, body, youtube_id='abcdefghijk'):
        return self.client.post(f'/api/videos/{youtube_id}/questions/', body, format='json')

    def test_anonymous_question_is_refused(self, api):
        response = self.ask({'text': 'what is a neuron?'})
        self.assertEqual(response.status_code, 403)  # DRF's session login answers 403, not 401
        self.assertFalse(Question.objects.exists())

    def test_logged_in_question_is_saved(self, api):
        api.return_value.fetch.return_value = FAKE_CAPTIONS
        self.client.post('/api/videos/', {'url': 'abcdefghijk'}, format='json')
        self.client.force_login(self.user)
        response = self.ask({'text': ' what is a neuron? '})

        self.assertEqual(response.status_code, 201)
        question = Question.objects.get()
        self.assertEqual((question.user, question.text), (self.user, 'what is a neuron?'))

    def test_unknown_video_or_empty_question(self, api):
        self.client.force_login(self.user)
        self.assertEqual(self.ask({'text': 'hello?'}, 'zzzzzzzzzzz').status_code, 404)
        for body in [{'text': ''}, {'text': '   '}, {}, {'text': 42}, ['not', 'a', 'dict']]:
            with self.subTest(body=body):
                self.assertEqual(self.ask(body).status_code, 400)


# NOTE: Tests for top_parts, i.e., which parts Jev passes on to the answering AI

class RankingTests(APITestCase):

    def setUp(self):
        self.video = Video.objects.create(youtube_id='abcdefghijk', title='Test video')
        self.scores = [0.80, 0.10, 0.60, 0.95, 0.20, 0.70, 0.55, 0.15, 0.90, 0.05, 0.85, 0.65]
        # each part starts on the minute, e.g. 'part 2' runs from 2:00 to 3:00 and has its own database ID
        self.parts = [Part.objects.create(video=self.video, start=i * 60.0, end=i * 60.0 + 60, text=f'part {i}') for i in range(len(self.scores))]

    def mock_jev(self, jev):
        # Jev calls can run in any order, so look up each score by the part's text.
        scores = {part.text: score for part, score in zip(self.parts, self.scores, strict=True)}

        def answer(*, state, questions):
            # copy the way Jev returns the score, i.e. answered.nouls['relevant'].noul
            return Mock(nouls={'relevant': Mock(noul=scores[state['part']])})

        # __enter__ returns the client we use as jev inside the with statement
        system_one = jev.return_value.__enter__.return_value.system_one
        # call answer for each part so the mock can give each one a different score
        system_one.side_effect = answer
        return system_one

    def test_short_video_passes_every_part_without_calling_jev(self):
        # at exactly eight parts there's nothing for Jev to leave out
        with patch('briefs.ranking.TypeSafeClient') as jev:
            self.assertEqual(top_parts(self.parts[:TOP], 'Why?'), self.parts[:TOP])
        jev.assert_not_called()

    def test_keeps_the_highest_scored_parts_in_video_order(self):
        with patch('briefs.ranking.score_parts', return_value=[i / 100 for i in range(TOP + 4)]):  # later parts score higher
            self.assertEqual(top_parts(self.parts, 'Why?'), self.parts[4:])

    @patch('briefs.ranking.TypeSafeClient')
    def test_each_part_is_scored_against_the_question(self, jev):
        system_one = self.mock_jev(jev)
        self.assertEqual(score_parts(self.parts, 'Why?'), self.scores)
        # each part should be sent once, regardless of which thread got there first
        self.assertCountEqual(
            [call.kwargs['state'] for call in system_one.call_args_list],
            [{'question': 'Why?', 'part': part.text} for part in self.parts],
        )

    # @patch passes the mocks in from the bottom up, hence jev then openai
    @patch('briefs.res.OpenAI')
    @patch('briefs.ranking.TypeSafeClient')
    def test_ask_sends_only_the_best_eight_parts_to_openai_in_video_order(self, jev, openai):
        self.mock_jev(jev)
        parse = openai.return_value.responses.parse
        # mock a reply quoting part 11 as it's one of the eight we expect OpenAI to see
        point = Point(explanation='The final section.', quote='part 11', part_id=self.parts[11].id)
        parse.return_value = Mock(status='completed', output_parsed=Answer(points=[point]), usage=None)
        response = self.client.post('/api/videos/abcdefghijk/ask/', {'question': 'Why?'}, format='json') # send a POST request to the ask endpoint with the question 'Why?'
        self.assertEqual(response.status_code, 200)
        parse.assert_called_once()

        # Parts 1, 4, 7 and 9 scored lowest. Keep the others in video order, with their original IDs and times.
        prompt = parse.call_args.kwargs['input']
        # [2] takes everything after 'Parts:', then [0] stops just before 'Question:'
        selected = prompt.partition('\n\nParts:\n')[2].partition('\n\nQuestion:')[0]
        expected = [
            f'[{self.parts[i].id}] {i}:00-{i + 1}:00\npart {i}'
            for i in (0, 2, 3, 5, 6, 8, 10, 11)
        ]
        self.assertEqual(selected, '\n\n'.join(expected))

    @patch('briefs.res.OpenAI')
    def test_rejects_a_real_quote_from_a_part_jev_left_out(self, openai):
        # part 1 is in the transcript but didn't make the top eight
        point = Point(explanation='Excluded.', quote='part 1', part_id=self.parts[1].id)
        openai.return_value.responses.parse.return_value = Mock(status='completed', output_parsed=Answer(points=[point]))
        # mock the scores so top_parts still has to pick the eight parts itself
        with patch('briefs.ranking.score_parts', return_value=self.scores):
            response = self.client.post('/api/videos/abcdefghijk/ask/', {'question': 'Why?'}, format='json')
        self.assertEqual(response.status_code, 502)

    def test_jev_failures_map_to_status_codes(self):  # never a 500, and OpenAI is not reached
        for error, code in [(TypeSafeAPIConnectionError('down'), 503), (TypeSafeError('no key'), 502)]:
            with self.subTest(error=type(error).__name__), patch('briefs.ranking.score_parts', side_effect=error), patch('briefs.res.OpenAI') as openai:
                response = self.client.post('/api/videos/abcdefghijk/ask/', {'question': 'Why?'}, format='json')
                self.assertEqual(response.status_code, code)
                self.assertIn('detail', response.data)
                openai.assert_not_called()
