from concurrent.futures import ThreadPoolExecutor

from typesafe_sdk import Noul, TypeSafeClient

MODEL = 'jev-latest'
TOP = 8  # parts passed on to the answering AI; TOP: maximum number of top-scored parts to consider
WORKERS = 8  # Jev calls in flight at once

RELEVANT = Noul(instructions='Does this part of the video help answer the question?')  # Jev answers with the probability of yes, 0 to 1


def score_parts(parts, question):  # one score per part, in the same order as the parts
    with TypeSafeClient(model=MODEL) as jev:

        def score(part):
            answered = jev.system_one(state={'question': question, 'part': part.text}, questions={'relevant': RELEVANT})
            return answered.nouls['relevant'].noul

        pool = ThreadPoolExecutor(WORKERS)
        try:
            return list(pool.map(score, parts))
        finally:
            pool.shutdown(cancel_futures=True)  # one failure drops the calls still queued


def top_parts(parts, question):  # the TOP highest-scored parts, back in video order
    if len(parts) <= TOP:
        return parts  # nothing to leave out, so Jev is not called
    scored = sorted(zip(score_parts(parts, question), parts), key=lambda pair: pair[0], reverse=True) # sort (score, part) pairs the highest first
    return sorted((part for score, part in scored[:TOP]), key=lambda part: part.start) # put the top eight in video order for the prompt
