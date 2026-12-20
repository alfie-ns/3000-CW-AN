

"""
Ranking: asks the Jev API how likely each part answers the question, keeps the best TOP.
"""
from concurrent.futures import ThreadPoolExecutor

from typesafe_sdk import Noul, TypeSafeClient


MODEL = 'jev-latest'
TOP = 8  # maximum number of top-scored parts passed on to the answering AI
WORKERS = 8  # 8 worker threads scoring the parts concurrently, i.e., 8 parts scored at the same time instead of one after another

RELEVANT = Noul(instructions='Does this part of the video help answer the question?')  # Jev answers with the probability of yes, 0 to 1


def score_parts(parts, question):  # one score per part, in the same order as the parts
    with TypeSafeClient(model=MODEL) as jev:

        def score(part):  # runs once per part, on one of the WORKERS threads
            answered = jev.system_one(state={'question': question, 'part': part.text}, questions={'relevant': RELEVANT}) # feed the question first followed by the part; 'relevant' names the answer
            return answered.nouls['relevant'].noul  # the probability of yes, 0 to 1, read back under that name

        pool = ThreadPoolExecutor(WORKERS)  # no `with`: its exit would still run every queued call
        try:
            return list(pool.map(score, parts))  # map hands the scores back in the parts' order
        finally:
            pool.shutdown(cancel_futures=True)  # one failure drops the calls still queued


def top_parts(parts, question):  # the TOP highest-scored parts, back in video order
    if len(parts) <= TOP:
        return parts  # nothing to leave out, so Jev is not called
    scored = sorted(zip(score_parts(parts, question), parts), key=lambda pair: pair[0], reverse=True) # sort (score, part) pairs the highest first; key is the score only, as tied pairs would compare the parts and fail
    return sorted((part for score, part in scored[:TOP]), key=lambda part: part.start) # put the top eight (TOP) in video order for the prompt
