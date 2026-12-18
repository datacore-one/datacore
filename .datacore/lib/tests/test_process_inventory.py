"""process_inventory names no machine or space of this install's (INS-3).

Which machines carry schedules comes from the roster (registry/infrastructure.yaml);
where the inventory is written comes from the space holding the `system` role
(install.yaml). A fresh install ships neither.
"""
import process_inventory as P


ROSTER = """roles:
  always_on: hub
servers:
  laptop: {kind: workstation}
  hub: {kind: server, ssh_alias: hub-alias}
  worker: {kind: server}
  gone: {kind: server, retired: true}
"""


def test_the_schedules_read_are_the_rosters_servers(tmp_path):
    infra = tmp_path / "infrastructure.yaml"
    infra.write_text(ROSTER)
    assert P.schedule_places(infra) == [("hub", False), ("hub", True), ("worker", False)]


def test_the_inventory_is_written_into_the_system_space(tmp_path):
    (tmp_path / "7-sys" / ".datacore").mkdir(parents=True)
    (tmp_path / "install.yaml").write_text("roles:\n  system: sys\n")
    assert P.default_out(tmp_path) == tmp_path / "7-sys" / "1-tracks" / "dev" / "architecture" / "processes.yaml"


def test_without_a_system_space_it_goes_to_the_personal_space(tmp_path):
    assert P.default_out(tmp_path).relative_to(tmp_path).parts[0] == "0-personal"


# The same command scheduled twice at the same time on one machine (2026-12-17: the
# pod's crontab ran its job check twice at 08:00, one line tagged and one not; the
# listing collapsed them into a set, so no overlap could be seen).
TWICE = """\
# job check
0 8 * * * set -a; . /home/agent/.datacore/datacore.env; set +a; DATACORE_V2=1 DATACORE_ROOT=/home/agent/Data python3 /home/agent/Data/.datacore/lib/job_verify.py --machine hub --alert telegram >> /home/agent/.datacore/state/job_verify.log 2>&1
7 * * * * /home/agent/Data/.datacore/lib/job_verify_notify.sh --machine hub # datacore-job:hub-job-verify-hourly
0 8 * * * DATACORE_V2=1 python3 ~/Data/.datacore/lib/job_verify.py --machine hub --alert telegram >> ~/.datacore/state/job_verify.log 2>&1 # datacore-job:job-verify-hub
0 9 * * * DATACORE_V2=1 python3 ~/Data/.datacore/lib/job_verify.py --machine hub --alert telegram >> ~/.datacore/state/job_verify.log 2>&1
"""


def test_a_command_scheduled_twice_at_the_same_time_is_named():
    assert P.twice(TWICE.splitlines()) == ["0 8 * * * job_verify.py --machine hub --alert telegram"]


def test_the_same_command_at_another_time_or_with_other_arguments_is_not_twice():
    assert P.twice(TWICE.splitlines()[2:]) == []


def test_a_command_scheduled_twice_is_an_overlap():
    flags = P.overlaps([], {"hub": ["(twice: 0 8 * * * job_verify.py --machine hub --alert telegram)"]})
    assert {"kind": "same-process-twice", "what": "0 8 * * * job_verify.py --machine hub --alert telegram",
            "by": ["hub"]} in flags
