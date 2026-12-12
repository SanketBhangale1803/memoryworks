"""Coarse lexical facets for statements about a person.

Expansion is directional. A category can retrieve an instance, while two
instances of the same category are not interchangeable. These are search
features only, never assertions of ownership or additions to the source text.
"""

import re

# Attribute headings and the vocabulary commonly used to describe them.
_FACETS = {
    "career occupation profession employment": "job work employer promotion hired career internship training apprenticeship program degree certification",
    "education qualification": "school college university degree course study studying program diploma graduate training certification",
    "family relative": "parent mother father sibling brother sister child children daughter son spouse wife husband cousin grandparent",
    "pet": "dog puppy cat kitten bird parrot fish rabbit hamster turtle veterinarian",
    "instrument": "guitar piano violin cello flute trumpet saxophone clarinet drum banjo ukulele harp",
    "hobby pastime leisure": "pottery knitting sewing gardening cooking baking painting drawing photography reading hiking cycling fishing camping dancing singing woodworking",
    "sport athletics": "soccer football baseball basketball tennis volleyball hockey cricket golf swimming running cycling skiing climbing",
    "art artwork": "drawing painting sculpture sketch photography pottery illustration mural",
    "music": "song concert band choir orchestra singing album musician",
    "residence housing": "home house apartment flat rent moved live living neighborhood",
    "transport transportation vehicle": "car bike bicycle motorcycle truck train bus subway commute commuting",
    "finance finances money": "income salary savings loan debt tax budget insurance investment",
    "health healthcare": "doctor appointment hospital clinic illness surgery treatment medicine medication therapy",
    "travel trip vacation": "visit visited flight airport hotel journey abroad tour destination passport",
    "outage disruption": "incident downtime interruption unavailable failure rollback recovery",
    "deadline schedule": "due milestone delivery timeline launch delay postponed",
    "equipment hardware": "computer laptop monitor phone printer keyboard server router",
    "access permission": "account login password authorization credential role admin",
}


def _singular(term: str) -> str:
    if term.endswith("ies"):
        return term[:-3] + "y"
    if len(term) > 3 and term.endswith("s") and not term.endswith("ss"):
        return term[:-1]
    return term


_HEADINGS = {_singular(heading): group.split()[0] for group in _FACETS for heading in group.split()}
_MEMBERS: dict[str, set[str]] = {}
for group, related in _FACETS.items():
    for member in (group + " " + related).split():
        _MEMBERS.setdefault(_singular(member), set()).add(group.split()[0])


def requested_attributes(words: set[str]) -> set[str]:
    return {_HEADINGS[key] for word in words if (key := _singular(word)) in _HEADINGS}


def attributes(words: list[str]) -> set[str]:
    return {facet for word in words for facet in _MEMBERS.get(_singular(word.casefold()), ())}


def attribute_keys(speaker: str, facets: set[str]) -> list[str]:
    return [f"speaker:{speaker.casefold()}:{facet}" for facet in sorted(facets)]


def transcript_keys(text: str) -> list[str]:
    keys = set()
    for line in text.splitlines()[1:]:
        speaker, sep, message = line.partition(": ")
        if sep:
            keys.update(attribute_keys(speaker, attributes(re.findall(r"\w+", message))))
    return sorted(keys)
