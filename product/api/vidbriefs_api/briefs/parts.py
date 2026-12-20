# Keep parts within 60 seconds and 180 words where possible
MAX_SECONDS = 60
MAX_WORDS = 180


def _too_big(lines):
    seconds = max(line.start + line.duration for line in lines) - lines[0].start  # captions can overlap
    words = sum(len(line.text.split()) for line in lines)
    return seconds > MAX_SECONDS or words > MAX_WORDS


def cut_parts(fetched):  # caption lines -> (start, end, text) parts, never splitting a line
    parts, current = [], []
    for line in sorted(fetched, key=lambda line: line.start):
        # Start a new part if adding this caption would exceed either limit
        if current and _too_big(current + [line]):
            parts.append(current)
            current = []
        current.append(line)
    if current:
        parts.append(current)
    # Combine each part's captions with its earliest start and latest end time
    return [(p[0].start, max(line.start + line.duration for line in p), ' '.join(line.text for line in p)) for p in parts]
