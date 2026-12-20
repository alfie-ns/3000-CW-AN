import logging
import re
import time
from urllib.parse import parse_qs, urlparse
from xml.etree.ElementTree import ParseError

from django.shortcuts import render
from openai import APIConnectionError, AuthenticationError, OpenAIError, PermissionDeniedError, RateLimitError
from requests import RequestException
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from typesafe_sdk import TypeSafeAPIConnectionError, TypeSafeAuthenticationError, TypeSafeError, TypeSafePermissionDeniedError, TypeSafeRateLimitError
from youtube_transcript_api import (
    AgeRestricted, CouldNotRetrieveTranscript, InvalidVideoId, NoTranscriptFound,
    RequestBlocked, TranscriptsDisabled, VideoUnavailable, VideoUnplayable, YouTubeRequestFailed,
)

from .models import Question, Video
from .res import UnverifiedAnswer, ask
from .serialisers import VideoSerializer
from .transcripts import fetch_transcript, fully_stored

 
# Create your views here.

FETCH_ERRORS = [  # specific first, the library's catch-all last
    (InvalidVideoId, 400, 'Not a valid YouTube video'),
    (VideoUnavailable, 404, 'This video is unavailable'),
    (TranscriptsDisabled, 422, 'Captions are turned off for this video'),
    (NoTranscriptFound, 422, 'This video has no English transcript'),
    ((AgeRestricted, VideoUnplayable), 422, 'This video cannot be played without signing in'),
    ((RequestBlocked, YouTubeRequestFailed, RequestException), 503, 'YouTube could not be reached; try again'),
    ((CouldNotRetrieveTranscript, ParseError), 502, 'The transcript could not be fetched; try again'),  # ParseError: malformed captions from YouTube
]

ASK_ERRORS = [  # specific first, the SDK's catch-all last
    ((AuthenticationError, PermissionDeniedError), 503, 'The AI service is not set up; check the API key'),
    (RateLimitError, 503, 'The AI service is busy or out of credit; try again'),
    (APIConnectionError, 503, 'The AI service could not be reached; try again'),  # timeouts too
    (OpenAIError, 502, 'The AI service could not answer; try again'),  # a missing key lands here
]

RANK_ERRORS = [  # check specific Jev errors before the catch-all
    ((TypeSafeAuthenticationError, TypeSafePermissionDeniedError), 503, 'The ranking service is not set up; check the API key'),
    (TypeSafeRateLimitError, 503, 'The ranking service is busy or out of credit; try again'),
    (TypeSafeAPIConnectionError, 503, 'The ranking service could not be reached; try again'),  # timeouts too
    (TypeSafeError, 502, 'The ranking service could not rank the video; try again'),  # a missing key lands here
]

log = logging.getLogger(__name__)

YOUTUBE_ID = re.compile(r'[A-Za-z0-9_-]{11}')


def youtube_id_from(url):  # watch?v=, youtu.be/, shorts/, embed/, live/ links, or a bare id
    url = url.strip()
    if YOUTUBE_ID.fullmatch(url):
        return url
    try:
        parts = urlparse(url if '://' in url else f'https://{url}')
    except ValueError:  # e.g. an unclosed '[' host
        return None
    host = (parts.hostname or '').removeprefix('www.').removeprefix('m.')
    path = parts.path.strip('/').split('/')  # '/shorts/x' -> ['shorts', 'x'], i.e., first element indicates type of YouTube URL

    if host == 'youtu.be': # short link that works on app-derived URL
        candidate = path[0]
    elif host in ('youtube.com', 'music.youtube.com') and path[0] == 'watch': # standard watch URL with 'v' query parameter
        candidate = parse_qs(parts.query).get('v', [''])[0] 
    elif host == 'youtube.com' and path[0] in ('shorts', 'embed', 'live') and len(path) > 1: # standard web URL for shorts, embed, or live videos
        candidate = path[1]
    else:
        return None
    return candidate if YOUTUBE_ID.fullmatch(candidate) else None


class VideoView(APIView):

    def post(self, request):
        url = request.data.get('url') if isinstance(request.data, dict) else None  # a JSON list body has no .get
        youtube_id = youtube_id_from(url) if isinstance(url, str) else None
        if not youtube_id: # catch non-youtube links
            return Response({'detail': 'Not a YouTube link'}, status=400)

        stored = Video.objects.filter(youtube_id=youtube_id, segments__isnull=False).exists()  # checked first; fetch_transcript stores it

        try:
            video = fetch_transcript(youtube_id) # use transcripts.py's fetch_transcript def(ined) function to store video's transcript segments in 'video'
        except (CouldNotRetrieveTranscript, RequestException, ParseError) as e:
            for kinds, code, message in FETCH_ERRORS:
                if isinstance(e, kinds):
                    return Response({'detail': message}, status=code)

        if video is None:  # YouTube returned an empty caption track
            return Response({'detail': "This video's transcript is empty"}, status=422)
        return Response(VideoSerializer(video).data, status=200 if stored else 201) # return serialised video data with status code (200 if already stored, 201 if newly created)


class AskView(APIView):

    # TODO: Incorporate rate-limiting to prevent abusive usage.

    def post(self, request, youtube_id):
        question = request.data.get('question') if isinstance(request.data, dict) else None
        if not isinstance(question, str) or not question.strip():
            return Response({'detail': 'Ask a question about the video'}, status=400)

        # a video can be stored without any parts, in which case we can't build the prompt
        video = Video.objects.filter(youtube_id=youtube_id, parts__isnull=False).distinct().first()
        if video is None:  # the app sends the link to /api/videos/ first
            return Response({'detail': 'Send this video to /api/videos/ first'}, status=404)

        start = time.monotonic()
        try:
            result, usage = ask(video, question.strip())
        except UnverifiedAnswer as error:
            # leave the question and transcript out of the logs
            log.warning('Unverified answer: %s', error)
            # reject the whole answer, e.g. for one wrong quote or an incomplete reply
            return Response({'detail': 'The AI service gave no verifiable answer; try again'}, status=502)
        except (OpenAIError, TypeSafeError) as e:
            # just log the type as the error itself can include the service's reply
            log.warning('OpenAI or Jev failed: %s', type(e).__name__)  # the app only sees the detail
            # ASK_ERRORS ends with OpenAIError and RANK_ERRORS with TypeSafeError, so we always get a match
            for kinds, code, message in ASK_ERRORS + RANK_ERRORS:
                if isinstance(e, kinds):
                    return Response({'detail': message}, status=code)

        return Response({
            **result, # ** because result now contains both 'answer' and 'points'
            'seconds': round(time.monotonic() - start, 1),  # effort trade-off
            # if OpenAI leaves usage out we don't know how many tokens it used
            'reasoning_tokens': usage.output_tokens_details.reasoning_tokens if usage else None,
        })


class QuestionView(APIView):
    permission_classes = [IsAuthenticated]  # a question belongs to someone's history

    def post(self, request, youtube_id):
        text = request.data.get('text') if isinstance(request.data, dict) else None
        if not isinstance(text, str) or not text.strip():
            return Response({'detail': 'Ask a question'}, status=400)
        video = Video.objects.filter(youtube_id=youtube_id).first()
        if video is None or not fully_stored(video):  # sending the link again rebuilds it
            return Response({'detail': 'Send the video link first'}, status=404)

        question = Question.objects.create(user=request.user, video=video, text=text.strip())
        return Response({'id': question.id, 'text': question.text}, status=201)
