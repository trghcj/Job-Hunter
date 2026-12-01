"""Insights from a user's matches, worked out on the fly (no AI, nothing stored).

Skill gaps: across the jobs on My jobs → Matches, which skills they ask for that the
user's resume lacks (what to learn or add next), and which of the user's own skills they
ask for most (what to put first). Each skill counts once per job, in any letter case.
"""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

TOP = 10


@dataclass(frozen=True)
class SkillCount:
    skill: str
    jobs: int  # matches asking for it
    percent: int  # of the matches that name any skill


@dataclass(frozen=True)
class SkillReport:
    jobs: int  # matches that name at least one known skill
    missing: tuple[SkillCount, ...]
    strong: tuple[SkillCount, ...]


def _ranked(counts: Counter[str], names: dict[str, Counter[str]], total: int,
            top: int) -> tuple[SkillCount, ...]:
    order = sorted(counts, key=lambda key: (-counts[key], names[key].most_common(1)[0][0]))
    return tuple(SkillCount(names[key].most_common(1)[0][0], counts[key],
                            round(100 * counts[key] / total)) for key in order[:top])


def skill_gaps(job_skills: Iterable[list[str] | None], have: Iterable[str],
               top: int = TOP) -> SkillReport:
    """Rank the skills named in the jobs: the ones not in `have`, and the ones in it."""
    mine = {s.lower() for s in have}
    counts: Counter[str] = Counter()
    names: dict[str, Counter[str]] = {}
    total = 0
    for skills in job_skills:
        seen = {s.lower(): s for s in skills or () if s and s.strip()}
        if not seen:
            continue
        total += 1
        for key, name in seen.items():
            counts[key] += 1
            names.setdefault(key, Counter())[name] += 1
    if not total:
        return SkillReport(0, (), ())
    missing = Counter({k: n for k, n in counts.items() if k not in mine})
    strong = Counter({k: n for k, n in counts.items() if k in mine})
    return SkillReport(total, _ranked(missing, names, total, top),
                       _ranked(strong, names, total, top))
