"""Skill-gap insights: which skills your matches ask for that your resume lacks."""

from jobhunter.insights import SkillCount, skill_gaps

JOBS = [
    ["Python", "AWS", "Docker"],
    ["Python", "AWS"],
    ["python", "SQL", "AWS", "AWS"],  # a skill counts once per job, any case
    ["Java", "Spring"],
    None,  # saved before skills were found: not counted
    [],  # names no known skill: not counted
]


def test_missing_skills_ranked_by_how_many_matches_ask():
    report = skill_gaps(JOBS, have={"python", "SQL"})
    assert report.jobs == 4
    assert report.missing[:2] == (SkillCount("AWS", 3, 75), SkillCount("Docker", 1, 25))
    assert [s.skill for s in report.missing] == ["AWS", "Docker", "Java", "Spring"]


def test_strongest_skills_are_the_ones_you_have():
    report = skill_gaps(JOBS, have={"Python", "sql"})
    assert report.strong == (SkillCount("Python", 3, 75), SkillCount("SQL", 1, 25))


def test_ties_sorted_by_name_and_top_limit():
    jobs = [[f"S{i}"] for i in range(15)]
    report = skill_gaps(jobs, have=set(), top=10)
    assert len(report.missing) == 10 and report.missing[0].skill == "S0"
    assert report.missing[1].skill == "S1" and report.missing[2].skill == "S10"


def test_percent_is_rounded():
    report = skill_gaps([["AWS"], [], ["Go"], ["Go"]], have=set())  # 3 jobs with skills
    assert report.missing == (SkillCount("Go", 2, 67), SkillCount("AWS", 1, 33))


def test_no_jobs_with_skills():
    report = skill_gaps([None, []], have={"Python"})
    assert report.jobs == 0 and report.missing == () and report.strong == ()


def test_name_shown_as_the_job_spells_it_most():
    report = skill_gaps([["PostgreSQL"], ["postgresql"], ["PostgreSQL"]], have=set())
    assert report.missing == (SkillCount("PostgreSQL", 3, 100),)
