import re

from openai import OpenAI
from pydantic import BaseModel, ValidationError

from .ranking import top_parts

''''
TODO:
- [X] `gpt-6.1-terra` at max effort
- [ ] `gemini-4-hydrogen` at xhigh or high effort while visually watch the video
- [ ] consider lowering 6.1 terra effort if sufficient performance
'''

MODEL = 'gpt-6.1-terra'
EFFORT = 'max'

RULES = '''You are `VidBriefs`: a concise answerer.

Answer the question using only the numbered parts of the video below.
Keep it short (concise).
For each point, give a brief explanation in your own words and one short, direct quote that supports it.
Copy consecutive words exactly from one part, preserving spelling, case and punctuation. Use that part's ID.
Leave out speech marks and citations from the explanation. Do not wrap the quote in speech marks.
VidBriefs adds the speech marks and part number.
If the parts do not answer the question, return an empty list of points.'''


# ask for the quote and its part ID separately so we can check both before adding the speech marks
class Point(BaseModel):
    explanation: str
    quote: str
    part_id: int


class Answer(BaseModel):
    points: list[Point]


class UnverifiedAnswer(ValueError):
    pass


def clock(seconds):  # 754.2 -> '12:34'
    return f'{int(seconds) // 60}:{int(seconds) % 60:02d}'


def build_prompt(video, question):  # video-or-question rebuilt
    parts = list(video.parts.all())
    if not parts:
        raise ValueError(f'{video} has no parts yet; fetch its transcript first')
    length = clock(max(part.end for part in parts))  # from the latest *end*, not the last part's (overlapping captions mean the last part may not indeed end last)
    top = top_parts(parts, question)  # Jev's picks for this question, in video order
    numbered = '\n\n'.join(f'[{part.id}] {clock(part.start)}-{clock(part.end)}\n{part.text}' for part in top) # format the top parts with their IDs and timestamps
    # return the selected video parts first, followed by the question
    prompt = f'Video: "{video.title}", {length} long, cut into {len(parts)} parts, of which the {len(top)} most relevant to the question are below.\n\nParts:\n{numbered}\n\nQuestion: {question}'
    # check quotes against the exact parts we sent to OpenAI without asking Jev again
    return prompt, top


# keep words and numbers intact, e.g. don't take "5 degrees" from "-5 degrees"
# '−' is a minus, '‐' and '‑' are hyphens and '-' can be either in the captions
# keep a leading sign or dot before a digit, e.g. -.5
# don't count the last dot in 'Wait...5 steps' as a decimal point, or the plus in 'x+5' as a sign
# only join across a full stop or comma between digits, e.g. 1.5 or 100,000
# the last bit can repeat, e.g. to keep 'gpt-6.1-terra' as one word
WORD = re.compile(r"""
    (?:(?<![\w.])[+−-]?\.? (?=\d))?
    \w+
    (?: ['‐‑-]\w+           # e.g. can't or non-toxic
      | (?<=\d)[.,]\d\w*    # e.g. 1.5M or 100,000
    )*
""", re.VERBOSE)


def find_quote(text, quote):
    # a sentence can be split over several captions
    # a caption itself can have line breaks and extra spaces in it as well
    original = ' '.join(text.split())
    # ’ and ' are one character each, so we can use the same start and end positions in original
    source = original.replace('’', "'")
    phrase = ' '.join(quote.split()).replace('’', "'")
    # reject empty quotes and punctuation on its own, e.g. a full stop
    if not any(char.isalnum() for char in phrase):
        return None

    # mark where a quote would cut through a word, e.g. between 'un' and 'safe' in 'unsafe'
    inside_word = set()
    for word in WORD.finditer(source):
        # leave both ends free so we can still quote the whole word
        inside_word.update(range(word.start() + 1, word.end()))

    # escape the full stops in 'Wait...' so they can't stand for any three characters
    pattern = re.compile(re.escape(phrase), re.IGNORECASE)
    start = 0
    while match := pattern.search(source, start):
        if match.start() not in inside_word and match.end() not in inside_word:
            # keep the capitals and apostrophes from the captions
            return original[match.start():match.end()]
        # matches can overlap, e.g. "over and over" in "moreover and over and over"
        start = match.start() + 1
    return None


def format_answer(points, parts):
    if not points:
        return {
        'answer': 'The selected parts of the video do not answer this question.',
        'points': [],
    }

    # look up just the parts OpenAI saw, using their original IDs
    sources = {part.id: part for part in parts} # disregard part.text because we were previously creating a dictionary that associated each part's ID with its text alone
    lines = []
    verified = []
    for point in points:
        explanation = ' '.join(point.explanation.split())
        # reject extra double speech marks and IDs like [123] but still allow arr[0]
        if not explanation or re.search(r'["“”]|(?<!\w)\[\d+\]', explanation):
            raise UnverifiedAnswer('Missing explanation or extra quotation or citation')
        if point.part_id not in sources:
            raise UnverifiedAnswer('The cited part was not in the prompt')
        # find_quote() expects text, and we're now passing it an entire Part object.
        part = sources[point.part_id]
        quote = find_quote(part.text, point.quote)
        if not quote:
            raise UnverifiedAnswer('The quote did not match the cited part')
        lines.append(f'{explanation} “{quote}” [{point.part_id}]')
        verified.append({
            'explanation': explanation,
            'quote': quote,
            'part_id': part.id,
            'part_start': part.start,
            'part_end': part.end,
        })
    return {
        'answer': '\n\n'.join(lines),
        'points': verified,
    }


def ask(video, question):
    prompt, parts = build_prompt(video, question)
    try:
        # Pydantic checks the format of the reply, whilst we check each quote against the captions
        response = OpenAI().responses.parse(  # made per call
            model=MODEL,
            reasoning={'effort': EFFORT},  # max reasoning effort
            instructions=RULES,
            input=prompt,
            text_format=Answer,
        )
    except ValidationError as error:
        # Pydantic's error can include the reply, so give the view a short message to log
        raise UnverifiedAnswer('Malformed answer') from error
    if response.status != 'completed':
        raise UnverifiedAnswer('Incomplete answer')
    # an empty list of points is valid, whereas None means we didn't get a parsed answer
    if response.output_parsed is None:
        raise UnverifiedAnswer('No parsed answer')
    return format_answer(response.output_parsed.points, parts), response.usage
