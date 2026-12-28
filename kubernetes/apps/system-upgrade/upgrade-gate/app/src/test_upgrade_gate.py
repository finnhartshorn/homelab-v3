"""Unit tests for upgrade_gate. Run with:

    python3 -m unittest discover -s kubernetes/apps/system-upgrade/upgrade-gate/app/src -v
"""

from __future__ import annotations

import copy
import datetime as dt
import unittest

import upgrade_gate as ug
from upgrade_gate import KUBERNETES, TALOS, Candidate, Config, Version

UTC = dt.timezone.utc

TALOS_CR = """---
apiVersion: tuppr.home-operations.com/v1alpha1
kind: TalosUpgrade
metadata:
  name: cluster
spec:
  # comment mentioning version: v9.9.9 should not count
  talos:
    version: {v}
  healthChecks:
    - apiVersion: v1
      kind: Node
"""

K8S_CR = """---
apiVersion: tuppr.home-operations.com/v1alpha1
kind: KubernetesUpgrade
metadata:
  name: cluster
spec:
  kubernetes:
    version: {v}
"""

TALCONFIG = """# yaml-language-server: $schema=...
---
talosVersion: {t}
# renovate: datasource=docker depName=ghcr.io/siderolabs/kubelet
kubernetesVersion: {k}

clusterName: kubernetes
nodes:
  - hostname: "node1"
    ipAddress: "192.168.1.202"
    controlPlane: true
  - hostname: "node2"
    controlPlane: true
  - hostname: node3
    controlPlane: true
"""


def talos_cr(v="v1.14.7"):
    return TALOS_CR.format(v=v)


def k8s_cr(v="v1.37.3"):
    return K8S_CR.format(v=v)


def talconfig(t="v1.14.7", k="1.37.3"):
    return TALCONFIG.format(t=t, k=k)


def desired(t="v1.14.7", k="v1.37.3"):
    return ug.Desired(Version.parse(t), Version.parse(k), ["node1", "node2", "node3"])


def node(name, talos="v1.14.7", kubelet="v1.37.3", ready=True, cordoned=False):
    return {
        "metadata": {"name": name},
        "spec": {"unschedulable": True} if cordoned else {},
        "status": {
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "nodeInfo": {"osImage": f"Talos ({talos})", "kubeletVersion": kubelet},
        },
    }


def cp_pods(version="v1.37.3", nodes=("node1", "node2", "node3")):
    pods = []
    for n in nodes:
        for c in ug.CONTROL_PLANE_COMPONENTS:
            pods.append(
                {
                    "metadata": {"name": f"{c}-{n}"},
                    "spec": {"containers": [{"name": c, "image": f"registry.k8s.io/{c}:{version}"}]},
                    "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
                }
            )
    # Unrelated pod is ignored.
    pods.append({"metadata": {"name": "coredns-abc"}, "spec": {"containers": []}, "status": {}})
    return pods


def tuppr(kind, version, phase="Completed", completed="2026-12-10T03:00:00Z", gen=3, observed=3, **status):
    st = {"phase": phase, "observedGeneration": observed, "completedAt": completed}
    if kind == KUBERNETES:
        st["currentVersion"] = version
    st.update(status)
    return {"metadata": {"generation": gen}, "spec": {kind: {"version": version}}, "status": st}


def etcd(healthy="true", checked="2026-12-11T00:59:00Z", detail=""):
    return {"data": {"healthy": healthy, "checkedAt": checked, "detail": detail}}


KUBECTL_FILES = (
    "kubernetes/apps/system-upgrade/etcd-health-watcher/app/deployment.yaml",
    "kubernetes/apps/system-upgrade/tuppr-log-capture/app/deployment.yaml",
    "kubernetes/apps/system-upgrade/tuppr-watchdog/app/cronjob.yaml",
)


def kubectl_diff(old="1.37.3", new="1.37.4", paths=KUBECTL_FILES):
    """PR files entries bumping docker.io/alpine/k8s, as GitHub returns them."""
    return [
        {
            "filename": path,
            "patch": (
                "@@ -26,7 +26,7 @@ spec:\n"
                "           # renovate: datasource=docker depName=alpine/k8s\n"
                f"-          image: docker.io/alpine/k8s:{old}\n"
                f"+          image: docker.io/alpine/k8s:{new}\n"
                "           env:"
            ),
        }
        for path in paths
    ]


def talos_constants(k8s):
    return (
        "const (\n\t// DefaultKubernetesVersion is the default target version of the control plane.\n"
        f'\tDefaultKubernetesVersion = "{k8s}"\n)\n'
    )


def cr_diff(path, old, new):
    return {"filename": path, "patch": f"@@ -8 +8 @@\n-    version: {old}\n+    version: {new}"}


# 2026-12-11 12:00 in Sydney (AEDT, UTC+11) == 01:00 UTC.
NOON_SYD = dt.datetime(2026, 12, 11, 1, 0, tzinfo=UTC)


class VersionTests(unittest.TestCase):
    def test_parse_with_and_without_v(self):
        self.assertEqual(Version.parse("v1.37.3"), Version(1, 37, 3))
        self.assertEqual(Version.parse("1.37.3"), Version(1, 37, 3))
        self.assertEqual(str(Version.parse("1.37.3")), "v1.37.3")

    def test_rejects_prerelease(self):
        with self.assertRaises(ValueError):
            Version.parse("v1.15.0-alpha.2")
        self.assertIsNone(Version.try_parse("v1.15.0-alpha.2"))

    def test_ordering_is_numeric(self):
        self.assertLess(Version.parse("1.9.0"), Version.parse("1.10.0"))

    def test_step_rules(self):
        cur = Version.parse("1.37.3")
        self.assertIsNone(ug.step_problem(cur, Version.parse("1.37.4")))
        self.assertIsNone(ug.step_problem(cur, Version.parse("1.38.0")))
        self.assertIsNone(ug.step_problem(cur, Version.parse("1.38.5")))
        self.assertIn("skips 1 minor", ug.step_problem(cur, Version.parse("1.39.0")))
        self.assertIn("major", ug.step_problem(cur, Version.parse("2.0.0")))
        self.assertIn("not newer", ug.step_problem(cur, Version.parse("1.37.3")))
        self.assertIn("not newer", ug.step_problem(cur, Version.parse("1.36.9")))


class ParseTests(unittest.TestCase):
    def test_cr_version_ignores_comments(self):
        self.assertEqual(ug.parse_cr_version(talos_cr("v1.14.7")), Version(1, 14, 7))
        self.assertEqual(ug.parse_cr_version(k8s_cr("v1.37.3")), Version(1, 37, 3))

    def test_cr_version_requires_exactly_one(self):
        with self.assertRaises(ValueError):
            ug.parse_cr_version("spec: {}\n")
        with self.assertRaises(ValueError):
            ug.parse_cr_version("  version: v1.0.0\n  version: v1.0.1\n")

    def test_talconfig(self):
        tc = ug.parse_talconfig(talconfig())
        self.assertEqual(tc.talos, Version(1, 14, 7))
        self.assertEqual(tc.kubernetes, Version(1, 37, 3))
        self.assertEqual(tc.hostnames, ["node1", "node2", "node3"])

    def test_build_desired_flags_lockstep_drift(self):
        d, problems = ug.build_desired(talos_cr("v1.14.8"), k8s_cr(), talconfig())
        self.assertEqual(d.talos, Version(1, 14, 8))
        self.assertTrue(any("talosVersion" in p for p in problems))
        _, problems = ug.build_desired(talos_cr(), k8s_cr(), talconfig())
        self.assertEqual(problems, [])


class ClusterCheckTests(unittest.TestCase):
    def test_all_good(self):
        nodes = [node("node1"), node("node2"), node("node3")]
        self.assertEqual(ug.check_nodes(nodes, desired()), [])
        self.assertEqual(ug.check_control_plane(cp_pods(), "v1.37.3", desired()), [])

    def test_node_on_old_talos(self):
        nodes = [node("node1"), node("node2", talos="v1.14.6"), node("node3")]
        problems = ug.check_nodes(nodes, desired())
        self.assertEqual(problems, ["node node2 runs Talos v1.14.6, want v1.14.7"])

    def test_node_on_old_kubelet_not_ready_cordoned(self):
        nodes = [node("node1", kubelet="v1.37.2", ready=False, cordoned=True), node("node2"), node("node3")]
        problems = ug.check_nodes(nodes, desired())
        self.assertIn("node node1 is not Ready", problems)
        self.assertIn("node node1 is cordoned", problems)
        self.assertIn("node node1 runs kubelet v1.37.2, want v1.37.3", problems)

    def test_missing_node(self):
        problems = ug.check_nodes([node("node1"), node("node2")], desired())
        self.assertIn("node node3 from talconfig.yaml is missing from the cluster", problems)

    def test_unreadable_os_image(self):
        n = node("node1")
        n["status"]["nodeInfo"]["osImage"] = "Ubuntu 24.04"
        problems = ug.check_nodes([n, node("node2"), node("node3")], desired())
        self.assertTrue(any("can't read Talos version" in p for p in problems))

    def test_control_plane_lagging(self):
        pods = cp_pods()
        pods[0]["spec"]["containers"][0]["image"] = "registry.k8s.io/kube-apiserver:v1.37.2@sha256:abc"
        problems = ug.check_control_plane(pods, "v1.37.2", desired())
        self.assertIn("kube-apiserver serves v1.37.2, want v1.37.3", problems)
        self.assertIn("pod kube-apiserver-node1 runs v1.37.2, want v1.37.3", problems)

    def test_control_plane_missing_component(self):
        pods = [p for p in cp_pods() if not p["metadata"]["name"].startswith("kube-scheduler")]
        problems = ug.check_control_plane(pods, "v1.37.3", desired())
        self.assertIn("no kube-scheduler pods found in kube-system", problems)

    def test_tuppr_completed(self):
        now = NOON_SYD
        soak = dt.timedelta(minutes=60)
        self.assertEqual(ug.check_tuppr(TALOS, tuppr(TALOS, "v1.14.7"), desired(), now, soak), [])
        self.assertEqual(ug.check_tuppr(KUBERNETES, tuppr(KUBERNETES, "v1.37.3"), desired(), now, soak), [])

    def test_tuppr_not_reconciled(self):
        problems = ug.check_tuppr(TALOS, tuppr(TALOS, "v1.14.6"), desired(), NOON_SYD, dt.timedelta(0))
        self.assertTrue(any("Flux hasn't reconciled" in p for p in problems))

    def test_tuppr_in_progress_and_failed_nodes(self):
        cr = tuppr(TALOS, "v1.14.7", phase="Rebooting", failedNodes=[{"nodeName": "node2"}], rebootingNodes=[{}])
        problems = ug.check_tuppr(TALOS, cr, desired(), NOON_SYD, dt.timedelta(0))
        self.assertTrue(any("phase is Rebooting" in p for p in problems))
        self.assertIn("TalosUpgrade has failed nodes: node2", problems)
        self.assertIn("TalosUpgrade still has nodes rebooting", problems)

    def test_tuppr_stale_status(self):
        problems = ug.check_tuppr(KUBERNETES, tuppr(KUBERNETES, "v1.37.3", gen=4, observed=3), desired(), NOON_SYD, dt.timedelta(0))
        self.assertTrue(any("stale" in p for p in problems))

    def test_tuppr_k8s_current_version_lagging(self):
        cr = tuppr(KUBERNETES, "v1.37.3", currentVersion="v1.37.2")
        problems = ug.check_tuppr(KUBERNETES, cr, desired(), NOON_SYD, dt.timedelta(0))
        self.assertIn("KubernetesUpgrade reports current version v1.37.2, want v1.37.3", problems)

    def test_tuppr_soak(self):
        cr = tuppr(TALOS, "v1.14.7", completed="2026-12-11T00:30:00Z")
        problems = ug.check_tuppr(TALOS, cr, desired(), NOON_SYD, dt.timedelta(minutes=60))
        self.assertTrue(any("soaking for another 31 min" in p for p in problems), problems)

    def test_tuppr_missing(self):
        self.assertEqual(ug.check_tuppr(TALOS, None, desired(), NOON_SYD, dt.timedelta(0)), ["TalosUpgrade/cluster not found"])

    def test_etcd(self):
        age = dt.timedelta(minutes=5)
        self.assertEqual(ug.check_etcd(etcd(), NOON_SYD, age), [])
        self.assertTrue(ug.check_etcd(etcd(healthy="false", detail=" 1.2.3.4=timeout;"), NOON_SYD, age)[0].startswith("etcd-health reports unhealthy"))
        self.assertTrue(any("stale" in p for p in ug.check_etcd(etcd(checked="2026-12-11T00:40:00Z"), NOON_SYD, age)))
        self.assertEqual(len(ug.check_etcd(None, NOON_SYD, age)), 1)


class TimingTests(unittest.TestCase):
    cfg = Config()

    def at(self, y, m, d, hh, mm, tz="Australia/Sydney"):
        return dt.datetime(y, m, d, hh, mm, tzinfo=ug.ZoneInfo(tz)).astimezone(UTC)

    def test_daytime_ok(self):
        last = self.at(2026, 12, 10, 12, 0)  # merged yesterday, applied last night
        self.assertEqual(ug.timing_problems(self.at(2026, 12, 11, 12, 0), self.cfg, last), [])

    def test_inside_window(self):
        problems = ug.timing_problems(self.at(2026, 12, 11, 2, 30), self.cfg, None)
        self.assertTrue(problems[0].startswith("inside the maintenance window"))

    def test_window_end_is_exclusive(self):
        self.assertEqual(ug.timing_problems(self.at(2026, 12, 11, 5, 0), self.cfg, None), [])

    def test_blackout_before_window(self):
        problems = ug.timing_problems(self.at(2026, 12, 11, 0, 30), self.cfg, None)
        self.assertTrue(problems[0].startswith("within 60 min"))
        self.assertEqual(ug.timing_problems(self.at(2026, 12, 10, 23, 59), self.cfg, None), [])

    def test_already_merged_since_last_window(self):
        last = self.at(2026, 12, 11, 9, 0)
        problems = ug.timing_problems(self.at(2026, 12, 11, 15, 0), self.cfg, last)
        self.assertEqual(len(problems), 1)
        self.assertIn("one per night", problems[0])

    def test_late_evening_merge_counts_for_tonight(self):
        # Merged 22:00 on the 10th; at 23:00 on the 10th the last window
        # began 01:00 on the 10th, so another merge is blocked.
        last = self.at(2026, 12, 10, 22, 0)
        self.assertTrue(ug.timing_problems(self.at(2026, 12, 10, 23, 0), self.cfg, last))
        # The next day it's fine again.
        self.assertEqual(ug.timing_problems(self.at(2026, 12, 11, 9, 0), self.cfg, last), [])

    def test_dst_change(self):
        # Sydney DST starts 2026-10-04 02:00 -> 03:00. Window still starts at
        # 01:00 local either side of it.
        problems = ug.timing_problems(self.at(2026, 10, 4, 1, 30), self.cfg, None)
        self.assertTrue(problems and problems[0].startswith("inside"))
        self.assertEqual(ug.timing_problems(self.at(2026, 10, 4, 10, 0), self.cfg, None), [])


def pr(number=10, draft=False, mergeable=True, state="clean"):
    return {"number": number, "draft": draft, "mergeable": mergeable, "mergeable_state": state}


class CandidateTests(unittest.TestCase):
    cfg = Config()

    def test_classify(self):
        self.assertEqual(ug.classify_files([self.cfg.talos_cr_path, ".mise.toml", self.cfg.talconfig_path], self.cfg), (TALOS, None))
        self.assertEqual(ug.classify_files([self.cfg.kubernetes_cr_path], self.cfg), (KUBERNETES, None))
        self.assertEqual(ug.classify_files([".mise.toml"], self.cfg), (None, None))
        kind, problem = ug.classify_files([self.cfg.talos_cr_path, self.cfg.kubernetes_cr_path], self.cfg)
        self.assertIsNone(kind)
        self.assertIn("separate nights", problem)

    def evaluate(self, kind, cr_text, tc_text, base_tc=None, pr_=None, checks=None, files=None):
        c = Candidate(10, "t", "sha", kind=kind)
        if files is None and kind == KUBERNETES:
            target = ug.parse_cr_version(cr_text)
            files = kubectl_diff(new=f"{target.major}.{target.minor}.{target.patch}")
        ug.evaluate_candidate(c, desired(), cr_text, tc_text, base_tc or talconfig(), pr_ or pr(), checks, files)
        return c

    def test_talos_patch_ok(self):
        c = self.evaluate(TALOS, talos_cr("v1.14.8"), talconfig(t="v1.14.8"))
        self.assertTrue(c.eligible, c.problems)
        self.assertEqual(c.target, Version(1, 14, 8))

    def test_k8s_minor_ok(self):
        c = self.evaluate(KUBERNETES, k8s_cr("v1.38.0"), talconfig(k="1.38.0"))
        self.assertTrue(c.eligible, c.problems)

    def test_k8s_two_minors_rejected(self):
        c = self.evaluate(KUBERNETES, k8s_cr("v1.39.1"), talconfig(k="1.39.1"))
        self.assertFalse(c.eligible)
        self.assertTrue(any("skips" in p for p in c.problems))

    def test_k8s_waits_for_kubectl_image(self):
        # Like PR 368: kubelet bumped, alpine/k8s not published yet.
        files = [cr_diff(self.cfg.kubernetes_cr_path, "v1.37.3", "v1.37.4")]
        c = self.evaluate(KUBERNETES, k8s_cr("v1.37.4"), talconfig(k="1.37.4"), files=files)
        self.assertFalse(c.eligible)
        self.assertIn("waiting for docker.io/alpine/k8s v1.37.4: the PR only bumps kubelet so far", c.problems)

    def test_k8s_kubectl_image_version_must_match(self):
        files = [cr_diff(self.cfg.kubernetes_cr_path, "v1.37.3", "v1.37.4")] + kubectl_diff(new="1.37.5")
        c = self.evaluate(KUBERNETES, k8s_cr("v1.37.4"), talconfig(k="1.37.4"), files=files)
        self.assertFalse(c.eligible)
        self.assertTrue(any("alpine/k8s to v1.37.5" in p and "both must match" in p for p in c.problems), c.problems)

    def test_talos_pr_ignores_kubectl_image(self):
        c = self.evaluate(TALOS, talos_cr("v1.14.8"), talconfig(t="v1.14.8"), files=[])
        self.assertTrue(c.eligible, c.problems)

    def test_kubectl_image_problem(self):
        target = Version(1, 37, 4)
        self.assertIsNone(ug.kubectl_image_problem(kubectl_diff(), target))
        # Mixed versions across files.
        mixed = kubectl_diff(paths=KUBECTL_FILES[:2]) + kubectl_diff(new="1.37.3", old="1.37.2", paths=KUBECTL_FILES[2:])
        self.assertIn("v1.37.3", ug.kubectl_image_problem(mixed, target))
        # A new reference added without replacing one is fine only if it's
        # the target; a dangling old one being removed without a new one isn't.
        removed_only = [{"filename": KUBECTL_FILES[0], "patch": "-  image: docker.io/alpine/k8s:1.37.3"}] + kubectl_diff(paths=KUBECTL_FILES[1:])
        self.assertIn("replaces 3", ug.kubectl_image_problem(removed_only, target))
        # Diff unreadable.
        self.assertIn("can't read the diff", ug.kubectl_image_problem([{"filename": KUBECTL_FILES[0], "patch": None}], target))
        # Non-YAML file with no patch (binary) is ignored.
        self.assertIsNone(ug.kubectl_image_problem([{"filename": "logo.png", "patch": None}] + kubectl_diff(), target))

    def test_talconfig_out_of_lockstep(self):
        c = self.evaluate(TALOS, talos_cr("v1.14.8"), talconfig(t="v1.14.7"))
        self.assertTrue(any("talconfig.yaml on the PR says" in p for p in c.problems))

    def test_talconfig_changes_other_kind(self):
        c = self.evaluate(TALOS, talos_cr("v1.14.8"), talconfig(t="v1.14.8", k="1.38.0"))
        self.assertTrue(any("also changes talconfig's kubernetes" in p for p in c.problems))

    def test_pr_behind_main_is_not_changing_other_kind(self):
        # PR branched before k8s 1.37.3 landed on main: head and its merge
        # base both still say 1.37.2. That's not a change made by the PR.
        c = self.evaluate(
            TALOS,
            talos_cr("v1.14.8"),
            talconfig(t="v1.14.8", k="1.37.2"),
            base_tc=talconfig(t="v1.14.7", k="1.37.2"),
        )
        self.assertTrue(c.eligible, c.problems)

    def test_not_mergeable_or_draft_or_checks(self):
        c = self.evaluate(TALOS, talos_cr("v1.14.8"), talconfig(t="v1.14.8"), pr_=pr(draft=True, mergeable=None, state="dirty"), checks="failing checks: x=failure")
        self.assertIn("PR is a draft", c.problems)
        self.assertTrue(any("isn't mergeable" in p for p in c.problems))
        self.assertTrue(any("mergeable_state is dirty" in p for p in c.problems))
        self.assertIn("failing checks: x=failure", c.problems)

    def test_checks_problem(self):
        ok = [{"name": "test", "status": "completed", "conclusion": "success"}, {"name": "skip", "status": "completed", "conclusion": "skipped"}]
        self.assertIsNone(ug.checks_problem(ok, [{"context": "x", "state": "success"}]))
        self.assertEqual(ug.checks_problem([{"name": "a", "status": "in_progress"}], []), "checks still running: a")
        self.assertEqual(ug.checks_problem(ok + [{"name": "b", "status": "completed", "conclusion": "failure"}], []), "failing checks: b=failure")
        self.assertEqual(ug.checks_problem([], [{"context": "c", "state": "error"}]), "failing checks: c=error")

    def test_choose_prefers_talos(self):
        t = Candidate(1, "t", "s", kind=TALOS, target=Version(1, 14, 8))
        k = Candidate(2, "k", "s", kind=KUBERNETES, target=Version(1, 37, 4))
        self.assertIs(ug.choose([k, t], self.cfg), t)
        self.assertIs(ug.choose([t, k], self.cfg), t)

    def test_choose_talos_every_time_while_talos_prs_remain(self):
        # Two Talos steps queued behind one Kubernetes step: Talos goes
        # first, lowest version first, regardless of what merged last.
        t1 = Candidate(1, "t", "s", kind=TALOS, target=Version(1, 15, 0))
        t2 = Candidate(2, "t", "s", kind=TALOS, target=Version(1, 14, 8))
        k = Candidate(3, "k", "s", kind=KUBERNETES, target=Version(1, 37, 4))
        self.assertIs(ug.choose([k, t1, t2], self.cfg), t2)
        self.assertIs(ug.choose([k, t1], self.cfg), t1)
        self.assertIs(ug.choose([k], self.cfg), k)

    def test_ineligible_talos_holds_kubernetes(self):
        t = Candidate(1, "t", "s", kind=TALOS, target=Version(1, 14, 8), problems=["checks still running: a"])
        k1 = Candidate(2, "k", "s", kind=KUBERNETES, target=Version(1, 38, 0))
        k2 = Candidate(3, "k", "s", kind=KUBERNETES, target=Version(1, 37, 4))
        cands = [t, k1, k2]
        ug.apply_kind_order(cands, self.cfg)
        self.assertIsNone(ug.choose(cands, self.cfg))
        self.assertEqual(k1.problems, ["waiting for open talos PR #1 to merge first"])
        self.assertFalse(t.problems == [])
        # Once the Talos PR is gone the lowest Kubernetes step goes.
        k1 = Candidate(2, "k", "s", kind=KUBERNETES, target=Version(1, 38, 0))
        k2 = Candidate(3, "k", "s", kind=KUBERNETES, target=Version(1, 37, 4))
        cands = [k1, k2]
        ug.apply_kind_order(cands, self.cfg)
        self.assertIs(ug.choose(cands, self.cfg), k2)

    def test_kubernetes_first_holds_talos(self):
        cfg = Config(kind_order="kubernetes-first")
        t = Candidate(1, "t", "s", kind=TALOS, target=Version(1, 14, 8))
        k = Candidate(2, "k", "s", kind=KUBERNETES, target=Version(1, 37, 4), problems=["nope"])
        ug.apply_kind_order([t, k], cfg)
        self.assertEqual(t.problems, ["waiting for open kubernetes PR #2 to merge first"])
        self.assertIsNone(ug.choose([t, k], cfg))

    def test_kubectl_head_problem(self):
        target = Version(1, 37, 4)
        ok = {p: "image: docker.io/alpine/k8s:1.37.4\n" for p in KUBECTL_FILES}
        self.assertIsNone(ug.kubectl_head_problem(ok, target))
        stale = {**ok, KUBECTL_FILES[2]: "image: docker.io/alpine/k8s:1.37.3\n"}
        self.assertIn("still has docker.io/alpine/k8s 1.37.3", ug.kubectl_head_problem(stale, target))
        missing = {**ok, KUBECTL_FILES[1]: None}
        self.assertIn("not found on the PR", ug.kubectl_head_problem(missing, target))
        gone = {**ok, KUBECTL_FILES[0]: "image: something-else\n"}
        self.assertIn("no docker.io/alpine/k8s reference", ug.kubectl_head_problem(gone, target))
        mixed = {**ok, KUBECTL_FILES[0]: "a: docker.io/alpine/k8s:1.37.4\nb: docker.io/alpine/k8s:1.37.3\n"}
        self.assertIn("1.37.3", ug.kubectl_head_problem(mixed, target))

    def test_evaluate_uses_head_texts(self):
        cr, tc = k8s_cr("v1.37.4"), talconfig(k="1.37.4")
        stale = {p: "image: docker.io/alpine/k8s:1.37.4\n" for p in KUBECTL_FILES}
        stale[KUBECTL_FILES[2]] = "image: docker.io/alpine/k8s:1.37.3\n"
        c = Candidate(10, "t", "sha", kind=KUBERNETES)
        ug.evaluate_candidate(c, desired(), cr, tc, talconfig(), pr(), None, kubectl_diff(), stale)
        self.assertTrue(any("still has docker.io/alpine/k8s 1.37.3" in p for p in c.problems), c.problems)

    def test_talos_support_problem(self):
        talos = Version(1, 14, 8)
        src = talos_constants("1.37.1")
        # A newer patch of the supported minor is fine, the next minor isn't.
        self.assertIsNone(ug.talos_support_problem(src, talos, Version(1, 37, 4)))
        self.assertIsNone(ug.talos_support_problem(src, talos, Version(1, 36, 9)))
        self.assertIn("only supports Kubernetes up to v1.37", ug.talos_support_problem(src, talos, Version(1, 38, 0)))
        self.assertIsNone(ug.talos_support_problem(talos_constants("1.38.0"), Version(1, 15, 0), Version(1, 38, 0)))
        self.assertIn("can't find", ug.talos_support_problem("package constants", talos, Version(1, 37, 4)))

    def test_choose_fixed_order(self):
        t = Candidate(1, "t", "s", kind=TALOS, target=Version(1, 14, 8))
        k = Candidate(2, "k", "s", kind=KUBERNETES, target=Version(1, 37, 4))
        cfg = Config(kind_order="kubernetes-first")
        self.assertIs(ug.choose([t, k], cfg), k)


# --------------------------------------------------------------------------
# End-to-end with fakes
# --------------------------------------------------------------------------


class FakeGitHub:
    def __init__(self, cfg):
        self.cfg = cfg
        self.files = {}  # (path, ref) -> text
        self.prs = []  # full PR dicts
        self.pr_file_lists = {}
        self.checks = {}
        self.last_commits = {}
        self.merged = []
        self.constants = talos_constants("1.37.1")

    def file(self, path, ref):
        return self.files[(path, ref)]

    def talos_constants(self, talos):
        if isinstance(self.constants, Exception):
            raise self.constants
        return self.constants

    def open_prs(self):
        return [{"number": p["number"], "title": p["title"], "head": p["head"]} for p in self.prs]

    def pr(self, number):
        return next(p for p in self.prs if p["number"] == number)

    def pr_files(self, number):
        return self.pr_file_lists[number]

    def check_runs(self, sha):
        return self.checks.get(sha, [])

    def statuses(self, sha):
        return []

    def merge_base(self, head_sha):
        # All PRs branched from the commit before anything in the test moved.
        return "base0"

    def last_commit_time(self, path):
        return self.last_commits.get(path)

    def merge(self, number, sha, title):
        self.merged.append((number, sha))
        return {"merged": True}


class FakeKube:
    def __init__(self):
        self.objects = {}

    def get(self, path, missing_ok=False):
        if path in self.objects:
            return copy.deepcopy(self.objects[path])
        if missing_ok:
            return None
        raise ug.HTTPError(404, path, "not found")


def healthy_world(cfg):
    gh = FakeGitHub(cfg)
    gh.files[(cfg.talos_cr_path, "main")] = talos_cr()
    gh.files[(cfg.kubernetes_cr_path, "main")] = k8s_cr()
    gh.files[(cfg.talconfig_path, "main")] = talconfig()
    gh.files[(cfg.talconfig_path, "base0")] = talconfig()
    gh.last_commits[cfg.talos_cr_path] = dt.datetime(2026, 11, 27, 1, 55, tzinfo=UTC)
    gh.last_commits[cfg.kubernetes_cr_path] = dt.datetime(2026, 12, 5, 1, 7, tzinfo=UTC)

    # Open PRs: talos patch, k8s patch, and an unrelated one.
    def add_pr(number, title, sha, files, cr_path, cr_text, tc_text):
        gh.prs.append({"number": number, "title": title, "head": {"sha": sha}, "draft": False, "mergeable": True, "mergeable_state": "clean"})
        gh.pr_file_lists[number] = [f if isinstance(f, dict) else {"filename": f, "patch": ""} for f in files]
        if cr_path:
            gh.files[(cr_path, sha)] = cr_text
            gh.files[(cfg.talconfig_path, sha)] = tc_text
        gh.checks[sha] = [{"name": "Flux Local Test", "status": "completed", "conclusion": "success"}]

    add_pr(369, "fix(github-release): update talos group ( 1.14.7 → 1.14.8 )", "t369",
           [".mise.toml", cfg.talos_cr_path, cfg.talconfig_path], cfg.talos_cr_path, talos_cr("v1.14.8"), talconfig(t="v1.14.8"))
    add_pr(368, "fix(container): update ghcr.io/siderolabs/kubelet ( 1.37.3 → 1.37.4 )", "k368",
           [cfg.kubernetes_cr_path, cfg.talconfig_path] + kubectl_diff(), cfg.kubernetes_cr_path, k8s_cr("v1.37.4"), talconfig(k="1.37.4"))
    add_pr(370, "feat(container): update prowlarr", "p370", ["kubernetes/apps/arr/prowlarr/app/helmrelease.yaml"], None, None, None)

    for path in cfg.kubectl_image_paths:
        gh.files[(path, "k368")] = "          image: docker.io/alpine/k8s:1.37.4\n"

    kube = FakeKube()
    kube.objects["/api/v1/nodes"] = {"items": [node("node1"), node("node2"), node("node3")]}
    kube.objects["/version"] = {"gitVersion": "v1.37.3"}
    kube.objects["/api/v1/namespaces/kube-system/pods"] = {"items": cp_pods()}
    kube.objects["/apis/tuppr.home-operations.com/v1alpha1/talosupgrades/cluster"] = tuppr(TALOS, "v1.14.7")
    kube.objects["/apis/tuppr.home-operations.com/v1alpha1/kubernetesupgrades/cluster"] = tuppr(KUBERNETES, "v1.37.3")
    kube.objects["/api/v1/namespaces/system-upgrade/configmaps/etcd-health"] = etcd()
    return gh, kube


class RunTests(unittest.TestCase):
    def test_dry_run_picks_talos(self):
        cfg = Config(dry_run=True)
        gh, kube = healthy_world(cfg)
        r = ug.run(cfg, gh, kube, NOON_SYD)
        self.assertEqual(r.decision, "would-merge", r.reasons)
        # Both PRs are eligible; Talos goes first.
        self.assertEqual(r.chosen.number, 369)
        self.assertEqual(gh.merged, [])
        self.assertEqual({c.number for c in r.candidates}, {368, 369})

    def test_merges_when_enabled(self):
        cfg = Config(dry_run=False, github_token="x")
        gh, kube = healthy_world(cfg)
        r = ug.run(cfg, gh, kube, NOON_SYD)
        self.assertEqual(r.decision, "merged")
        self.assertEqual(gh.merged, [(369, "t369")])

    def test_no_token_never_merges(self):
        cfg = Config(dry_run=False, github_token="")
        gh, kube = healthy_world(cfg)
        r = ug.run(cfg, gh, kube, NOON_SYD)
        self.assertEqual(r.decision, "would-merge")
        self.assertEqual(gh.merged, [])

    def test_blocked_after_merge_until_cluster_catches_up(self):
        cfg = Config(dry_run=False, github_token="x")
        gh, kube = healthy_world(cfg)
        # Simulate the Talos PR having merged at 11:00 today: main moved on,
        # the cluster hasn't.
        gh.files[(cfg.talos_cr_path, "main")] = talos_cr("v1.14.8")
        gh.files[(cfg.talconfig_path, "main")] = talconfig(t="v1.14.8")
        gh.last_commits[cfg.talos_cr_path] = dt.datetime(2026, 12, 11, 0, 0, tzinfo=UTC)
        gh.prs = [p for p in gh.prs if p["number"] != 369]
        r = ug.run(cfg, gh, kube, NOON_SYD)
        self.assertEqual(r.decision, "blocked")
        self.assertEqual(gh.merged, [])
        joined = "\n".join(r.reasons)
        self.assertIn("runs Talos v1.14.7, want v1.14.8", joined)
        self.assertIn("one per night", joined)
        # The k8s PR is still shown as next in line.
        self.assertEqual(r.chosen.number, 368)

    def test_blocked_by_unhealthy_node(self):
        cfg = Config(dry_run=False, github_token="x")
        gh, kube = healthy_world(cfg)
        kube.objects["/api/v1/nodes"]["items"][1] = node("node2", ready=False)
        r = ug.run(cfg, gh, kube, NOON_SYD)
        self.assertEqual(r.decision, "blocked")
        self.assertIn("node node2 is not Ready", r.reasons)
        self.assertEqual(gh.merged, [])

    def test_k8s_pr_held_until_kubectl_image_bumped(self):
        cfg = Config(dry_run=False, github_token="x")
        gh, kube = healthy_world(cfg)
        gh.prs = [p for p in gh.prs if p["number"] != 369]  # no Talos PR
        gh.pr_file_lists[368] = [{"filename": cfg.kubernetes_cr_path, "patch": ""}, {"filename": cfg.talconfig_path, "patch": ""}]
        r = ug.run(cfg, gh, kube, NOON_SYD)
        self.assertEqual(r.decision, "nothing-to-do")
        self.assertEqual(gh.merged, [])
        self.assertIn("waiting for docker.io/alpine/k8s", r.to_configmap(NOON_SYD, cfg)["candidates"])
        # Renovate's next run adds the alpine/k8s bump to the same PR.
        gh.pr_file_lists[368] += kubectl_diff()
        r = ug.run(cfg, gh, kube, NOON_SYD)
        self.assertEqual(r.decision, "merged")
        self.assertEqual(gh.merged, [(368, "k368")])

    def test_ineligible_talos_pr_holds_kubernetes_pr(self):
        cfg = Config(dry_run=False, github_token="x")
        gh, kube = healthy_world(cfg)
        gh.checks["t369"] = [{"name": "Flux Local Test", "status": "in_progress"}]
        r = ug.run(cfg, gh, kube, NOON_SYD)
        self.assertEqual(r.decision, "nothing-to-do")
        self.assertEqual(gh.merged, [])
        self.assertIn("waiting for open talos PR #369", r.to_configmap(NOON_SYD, cfg)["candidates"])

    def test_k8s_pr_with_one_unbumped_kubectl_ref_is_held(self):
        cfg = Config(dry_run=False, github_token="x")
        gh, kube = healthy_world(cfg)
        gh.prs = [p for p in gh.prs if p["number"] != 369]
        # The diff shows 2 of 3 references moved (a clean-looking bump).
        gh.pr_file_lists[368] = [{"filename": cfg.kubernetes_cr_path, "patch": ""}, {"filename": cfg.talconfig_path, "patch": ""}] + kubectl_diff(paths=KUBECTL_FILES[:2])
        gh.files[(KUBECTL_FILES[2], "k368")] = "image: docker.io/alpine/k8s:1.37.3\n"
        r = ug.run(cfg, gh, kube, NOON_SYD)
        self.assertEqual(r.decision, "nothing-to-do")
        self.assertEqual(gh.merged, [])
        self.assertIn("tuppr-watchdog/app/cronjob.yaml still has docker.io/alpine/k8s 1.37.3", r.to_configmap(NOON_SYD, cfg)["candidates"])

    def test_k8s_minor_held_until_talos_supports_it(self):
        # Like PR 382: 1.38.0 merged while Talos 1.14 only supported 1.37.
        cfg = Config(dry_run=False, github_token="x")
        gh, kube = healthy_world(cfg)
        gh.prs = [p for p in gh.prs if p["number"] != 369]
        gh.files[(cfg.kubernetes_cr_path, "k368")] = k8s_cr("v1.38.0")
        gh.files[(cfg.talconfig_path, "k368")] = talconfig(k="1.38.0")
        gh.pr_file_lists[368] = [{"filename": cfg.kubernetes_cr_path, "patch": ""}] + kubectl_diff(new="1.38.0")
        for path in cfg.kubectl_image_paths:
            gh.files[(path, "k368")] = "image: docker.io/alpine/k8s:1.38.0\n"
        r = ug.run(cfg, gh, kube, NOON_SYD)
        self.assertEqual(r.decision, "nothing-to-do")
        self.assertEqual(gh.merged, [])
        self.assertIn("upgrade Talos first", r.to_configmap(NOON_SYD, cfg)["candidates"])
        gh.constants = talos_constants("1.38.0")
        self.assertEqual(ug.run(cfg, gh, kube, NOON_SYD).decision, "merged")

    def test_k8s_pr_held_when_talos_support_unknown(self):
        cfg = Config(dry_run=False, github_token="x")
        gh, kube = healthy_world(cfg)
        gh.prs = [p for p in gh.prs if p["number"] != 369]
        gh.constants = ug.HTTPError(404, "url", "not found")
        r = ug.run(cfg, gh, kube, NOON_SYD)
        self.assertEqual(r.decision, "nothing-to-do")
        self.assertEqual(gh.merged, [])
        self.assertIn("can't check which Kubernetes versions", r.to_configmap(NOON_SYD, cfg)["candidates"])

    def test_nothing_to_do(self):
        cfg = Config(dry_run=False, github_token="x")
        gh, kube = healthy_world(cfg)
        gh.prs = [p for p in gh.prs if p["number"] == 370]
        r = ug.run(cfg, gh, kube, NOON_SYD)
        self.assertEqual(r.decision, "nothing-to-do")

    def test_status_configmap(self):
        cfg = Config(dry_run=True)
        gh, kube = healthy_world(cfg)
        r = ug.run(cfg, gh, kube, NOON_SYD)
        data = r.to_configmap(NOON_SYD, cfg)
        self.assertEqual(data["decision"], "would-merge")
        self.assertEqual(data["desiredTalos"], "v1.14.7")
        self.assertTrue(data["pr"].startswith("#369 "))
        # Eligible on its own merits, but held behind the open Talos PR.
        self.assertIn("#368 kubernetes v1.37.4: waiting for open talos PR #369 to merge first", data["candidates"])
        self.assertTrue(all(isinstance(v, str) for v in data.values()))


class GitHubClientTests(unittest.TestCase):
    def test_requests(self):
        from unittest import mock

        cfg = Config(github_token="tok")
        gh = ug.GitHub(cfg)
        calls = []

        def fake(method, url, headers, body=None, context=None, raw=False):
            calls.append((method, url, headers, body, raw))
            if "/commits?" in url:
                return [{"commit": {"committer": {"date": "2026-12-05T01:07:45Z"}}}]
            if "/compare/" in url:
                return {"merge_base_commit": {"sha": "abc"}}
            return "text" if raw else {}

        with mock.patch.object(ug, "_request", fake):
            self.assertEqual(gh.last_commit_time(cfg.talos_cr_path), dt.datetime(2026, 12, 5, 1, 7, 45, tzinfo=UTC))
            self.assertEqual(gh.merge_base("deadbeef"), "abc")
            self.assertEqual(gh.file(cfg.talconfig_path, "main"), "text")
            gh.merge(369, "deadbeef", "fix: talos")
        base = "https://api.github.com/repos/finnhartshorn/homelab-v3"
        self.assertEqual(
            calls[0][1],
            base + "/commits?path=kubernetes%2Fapps%2Fsystem-upgrade%2Ftuppr%2Fconfig%2Ftalosupgrade.yaml&sha=main&per_page=1",
        )
        self.assertEqual(calls[0][2]["Authorization"], "Bearer tok")
        self.assertEqual(calls[1][1], base + "/compare/main...deadbeef")
        self.assertEqual(calls[2][1], base + "/contents/kubernetes/bootstrap/talos/talconfig.yaml?ref=main")
        self.assertTrue(calls[2][4])
        self.assertEqual(calls[3][0], "PUT")
        self.assertEqual(calls[3][1], base + "/pulls/369/merge")
        self.assertEqual(calls[3][3], {"sha": "deadbeef", "merge_method": "squash", "commit_title": "fix: talos (#369)"})

    def test_no_token_sends_no_auth(self):
        self.assertNotIn("Authorization", ug.GitHub(Config())._headers())


class ConfigTests(unittest.TestCase):
    def test_from_env(self):
        import os
        from unittest import mock

        env = {"DRY_RUN": "false", "GITHUB_TOKEN": " tok \n", "WINDOW_START_HOUR": "2", "KIND_ORDER": "kubernetes-first"}
        with mock.patch.dict(os.environ, env, clear=True):
            c = Config.from_env()
        self.assertFalse(c.dry_run)
        self.assertEqual(c.github_token, "tok")
        self.assertEqual(c.window_start_hour, 2)
        self.assertEqual(c.kind_order, "kubernetes-first")

    def test_defaults_to_dry_run(self):
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {}, clear=True):
            c = Config.from_env()
        self.assertTrue(c.dry_run)
        self.assertEqual(c.kind_order, "talos-first")

    def test_bad_values(self):
        import os
        from unittest import mock

        for env in ({"MERGE_METHOD": "yolo"}, {"KIND_ORDER": "alternate"}):
            with mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaises(ValueError):
                    Config.from_env()


if __name__ == "__main__":
    unittest.main()
