"""upgrade-gate: merge the next Talos/Kubernetes upgrade PR only once the
cluster has fully landed the previous one.

Runs as an hourly CronJob (see ../cronjob.yaml). Each run:

1. Reads the *desired* versions from the base branch on GitHub (the tuppr
   TalosUpgrade/KubernetesUpgrade CRs and talconfig.yaml), so a merge that
   Flux hasn't reconciled yet still counts as "not landed".
2. Reads the *actual* cluster state from the Kubernetes API: every node's
   Talos version (Node osImage) and kubelet version, the control-plane static
   pods' image tags, kube-apiserver's /version, the tuppr CR status, and the
   etcd-health ConfigMap published by etcd-health-watcher.
3. If everything matches and is healthy, and we're outside the nightly
   maintenance window with nothing merged since the last window began, picks
   at most ONE open upgrade PR that:
     - changes exactly one of talosupgrade.yaml / kubernetesupgrade.yaml
       (never both - one kind per night),
     - moves that version forward by at most one minor (patches are fine),
     - keeps talconfig.yaml in lockstep with the CR,
     - for Kubernetes, also moves docker.io/alpine/k8s to the same version,
     - for Kubernetes, targets a minor the current Talos version supports,
     - is mergeable with green checks,
   and merges it (unless DRY_RUN). Talos PRs go before Kubernetes PRs.
4. Publishes the decision and its reasons to the upgrade-gate-status
   ConfigMap so `kubectl -n system-upgrade get cm upgrade-gate-status -o yaml`
   shows why it did or didn't merge.

Standard library only, so it runs on a stock python image with no build step.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterable, Optional
from zoneinfo import ZoneInfo

TALOS = "talos"
KUBERNETES = "kubernetes"
KINDS = (TALOS, KUBERNETES)


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return int(raw)


@dataclasses.dataclass
class Config:
    github_repo: str = "finnhartshorn/homelab-v3"
    base_branch: str = "main"
    github_token: str = ""
    github_api: str = "https://api.github.com"
    dry_run: bool = True
    merge_method: str = "squash"

    talos_cr_path: str = "kubernetes/apps/system-upgrade/tuppr/config/talosupgrade.yaml"
    kubernetes_cr_path: str = "kubernetes/apps/system-upgrade/tuppr/config/kubernetesupgrade.yaml"
    talconfig_path: str = "kubernetes/bootstrap/talos/talconfig.yaml"
    # Every file that pins docker.io/alpine/k8s. A Kubernetes PR is only
    # eligible if, on its head commit, every reference in these files is at
    # the new version. Add a path here when a new file starts using the image.
    kubectl_image_paths: tuple = (
        "kubernetes/apps/system-upgrade/etcd-health-watcher/app/deployment.yaml",
        "kubernetes/apps/system-upgrade/tuppr-log-capture/app/deployment.yaml",
        "kubernetes/apps/system-upgrade/tuppr-watchdog/app/cronjob.yaml",
    )

    timezone: str = "Australia/Sydney"
    # Must match spec.maintenance.windows in the tuppr CRs.
    window_start_hour: int = 1
    window_duration_hours: int = 4
    # Don't merge this close to the next window, so Flux has time to
    # reconcile and nothing lands half-way through a window.
    blackout_before_window_minutes: int = 60
    # Wait this long after tuppr reports Completed before merging the next
    # step, as a soak period.
    min_soak_minutes: int = 60

    namespace: str = "system-upgrade"
    status_configmap: str = "upgrade-gate-status"
    etcd_health_configmap: str = "etcd-health"
    etcd_health_max_age_seconds: int = 300
    tuppr_cr_name: str = "cluster"

    # Which kind goes first when both have an eligible PR: talos-first |
    # kubernetes-first. Talos first by default, since a newer Talos usually
    # widens the Kubernetes versions it supports.
    kind_order: str = "talos-first"

    @classmethod
    def from_env(cls) -> "Config":
        c = cls()
        c.github_repo = os.environ.get("GITHUB_REPO", c.github_repo)
        c.base_branch = os.environ.get("GITHUB_BASE_BRANCH", c.base_branch)
        c.github_token = os.environ.get("GITHUB_TOKEN", "").strip()
        c.github_api = os.environ.get("GITHUB_API", c.github_api).rstrip("/")
        c.dry_run = _env_bool("DRY_RUN", c.dry_run)
        c.merge_method = os.environ.get("MERGE_METHOD", c.merge_method)
        c.talos_cr_path = os.environ.get("TALOS_CR_PATH", c.talos_cr_path)
        c.kubernetes_cr_path = os.environ.get("KUBERNETES_CR_PATH", c.kubernetes_cr_path)
        c.talconfig_path = os.environ.get("TALCONFIG_PATH", c.talconfig_path)
        raw_paths = os.environ.get("KUBECTL_IMAGE_PATHS", "")
        if raw_paths.strip():
            c.kubectl_image_paths = tuple(p.strip() for p in raw_paths.split(",") if p.strip())
        c.timezone = os.environ.get("TIMEZONE", c.timezone)
        c.window_start_hour = _env_int("WINDOW_START_HOUR", c.window_start_hour)
        c.window_duration_hours = _env_int("WINDOW_DURATION_HOURS", c.window_duration_hours)
        c.blackout_before_window_minutes = _env_int(
            "BLACKOUT_BEFORE_WINDOW_MINUTES", c.blackout_before_window_minutes
        )
        c.min_soak_minutes = _env_int("MIN_SOAK_MINUTES", c.min_soak_minutes)
        c.namespace = os.environ.get("POD_NAMESPACE", c.namespace)
        c.status_configmap = os.environ.get("STATUS_CONFIGMAP", c.status_configmap)
        c.etcd_health_configmap = os.environ.get("ETCD_HEALTH_CONFIGMAP", c.etcd_health_configmap)
        c.etcd_health_max_age_seconds = _env_int(
            "ETCD_HEALTH_MAX_AGE_SECONDS", c.etcd_health_max_age_seconds
        )
        c.kind_order = os.environ.get("KIND_ORDER", c.kind_order)
        if c.merge_method not in ("merge", "squash", "rebase"):
            raise ValueError(f"MERGE_METHOD must be merge, squash or rebase, not {c.merge_method!r}")
        if c.kind_order not in ("talos-first", "kubernetes-first"):
            raise ValueError(f"KIND_ORDER must be talos-first or kubernetes-first, not {c.kind_order!r}")
        return c

    def cr_path(self, kind: str) -> str:
        return self.talos_cr_path if kind == TALOS else self.kubernetes_cr_path


# --------------------------------------------------------------------------
# Versions
# --------------------------------------------------------------------------

_VERSION_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")


@dataclasses.dataclass(frozen=True, order=True)
class Version:
    major: int
    minor: int
    patch: int

    @classmethod
    def parse(cls, raw: str) -> "Version":
        m = _VERSION_RE.match(raw.strip())
        if not m:
            raise ValueError(f"not a release version: {raw!r}")
        return cls(int(m.group(1)), int(m.group(2)), int(m.group(3)))

    @classmethod
    def try_parse(cls, raw: Optional[str]) -> Optional["Version"]:
        if not raw:
            return None
        try:
            return cls.parse(raw)
        except ValueError:
            return None

    def __str__(self) -> str:
        return f"v{self.major}.{self.minor}.{self.patch}"


def step_problem(current: Version, target: Version) -> Optional[str]:
    """Why moving current -> target breaks the one-minor-at-a-time rule,
    or None if it's allowed."""
    if target <= current:
        return f"{target} is not newer than {current}"
    if target.major != current.major:
        return f"{current} -> {target} changes the major version"
    if target.minor - current.minor > 1:
        return f"{current} -> {target} skips {target.minor - current.minor - 1} minor version(s)"
    return None


# --------------------------------------------------------------------------
# Repo file parsing
# --------------------------------------------------------------------------

# Both tuppr CRs contain exactly one `version:` field (talos.version /
# kubernetes.version).
_CR_VERSION_RE = re.compile(r"^\s*version:\s*[\"']?(v?\d+\.\d+\.\d+)[\"']?\s*(?:#.*)?$", re.M)
_TALCONFIG_TALOS_RE = re.compile(r"^talosVersion:\s*[\"']?(v?\d+\.\d+\.\d+)[\"']?", re.M)
_TALCONFIG_K8S_RE = re.compile(r"^kubernetesVersion:\s*[\"']?(v?\d+\.\d+\.\d+)[\"']?", re.M)
_TALCONFIG_HOST_RE = re.compile(r"^\s*-\s*hostname:\s*[\"']?([A-Za-z0-9.-]+)[\"']?", re.M)


def parse_cr_version(text: str) -> Version:
    found = _CR_VERSION_RE.findall(text)
    if len(found) != 1:
        raise ValueError(f"expected exactly one version: field, found {len(found)}")
    return Version.parse(found[0])


@dataclasses.dataclass
class TalConfig:
    talos: Version
    kubernetes: Version
    hostnames: list[str]


def parse_talconfig(text: str) -> TalConfig:
    t = _TALCONFIG_TALOS_RE.search(text)
    k = _TALCONFIG_K8S_RE.search(text)
    if not t or not k:
        raise ValueError("talconfig.yaml is missing talosVersion or kubernetesVersion")
    return TalConfig(
        talos=Version.parse(t.group(1)),
        kubernetes=Version.parse(k.group(1)),
        hostnames=_TALCONFIG_HOST_RE.findall(text),
    )


@dataclasses.dataclass
class Desired:
    talos: Version
    kubernetes: Version
    hostnames: list[str]

    def version(self, kind: str) -> Version:
        return self.talos if kind == TALOS else self.kubernetes


def build_desired(talos_cr: str, kubernetes_cr: str, talconfig: str) -> tuple[Desired, list[str]]:
    """Desired state on the base branch, plus any lockstep problems."""
    problems: list[str] = []
    talos = parse_cr_version(talos_cr)
    k8s = parse_cr_version(kubernetes_cr)
    tc = parse_talconfig(talconfig)
    if tc.talos != talos:
        problems.append(f"base branch: talconfig talosVersion {tc.talos} != TalosUpgrade {talos}")
    if tc.kubernetes != k8s:
        problems.append(f"base branch: talconfig kubernetesVersion {tc.kubernetes} != KubernetesUpgrade {k8s}")
    if not tc.hostnames:
        problems.append("base branch: no node hostnames found in talconfig.yaml")
    return Desired(talos=talos, kubernetes=k8s, hostnames=tc.hostnames), problems


# --------------------------------------------------------------------------
# Cluster evaluation
# --------------------------------------------------------------------------

_TALOS_OS_IMAGE_RE = re.compile(r"Talos \((v\d+\.\d+\.\d+)\)")
CONTROL_PLANE_COMPONENTS = ("kube-apiserver", "kube-controller-manager", "kube-scheduler")


def parse_time(raw: Optional[str]) -> Optional[dt.datetime]:
    if not raw:
        return None
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _condition(obj: dict, ctype: str) -> Optional[dict]:
    for c in obj.get("status", {}).get("conditions", []) or []:
        if c.get("type") == ctype:
            return c
    return None


def check_nodes(nodes: list[dict], desired: Desired) -> list[str]:
    problems: list[str] = []
    seen: set[str] = set()
    for node in nodes:
        name = node.get("metadata", {}).get("name", "?")
        seen.add(name)
        ready = _condition(node, "Ready")
        if not ready or ready.get("status") != "True":
            problems.append(f"node {name} is not Ready")
        if node.get("spec", {}).get("unschedulable"):
            problems.append(f"node {name} is cordoned")
        info = node.get("status", {}).get("nodeInfo", {}) or {}
        os_image = info.get("osImage", "")
        m = _TALOS_OS_IMAGE_RE.search(os_image)
        talos = Version.try_parse(m.group(1)) if m else None
        if talos is None:
            problems.append(f"node {name}: can't read Talos version from osImage {os_image!r}")
        elif talos != desired.talos:
            problems.append(f"node {name} runs Talos {talos}, want {desired.talos}")
        kubelet = Version.try_parse(info.get("kubeletVersion"))
        if kubelet is None:
            problems.append(f"node {name}: can't read kubelet version {info.get('kubeletVersion')!r}")
        elif kubelet != desired.kubernetes:
            problems.append(f"node {name} runs kubelet {kubelet}, want {desired.kubernetes}")
    for host in desired.hostnames:
        if host not in seen:
            problems.append(f"node {host} from talconfig.yaml is missing from the cluster")
    if not nodes:
        problems.append("no nodes returned by the API")
    return problems


def _image_tag(image: str) -> str:
    # registry.k8s.io/kube-apiserver:v1.37.3[@sha256:...]
    image = image.split("@", 1)[0]
    last = image.rsplit("/", 1)[-1]
    return last.split(":", 1)[1] if ":" in last else ""


def check_control_plane(pods: list[dict], apiserver_version: Optional[str], desired: Desired) -> list[str]:
    problems: list[str] = []
    api = Version.try_parse((apiserver_version or "").split("+", 1)[0].split("-", 1)[0])
    if api is None:
        problems.append(f"can't read kube-apiserver version {apiserver_version!r}")
    elif api != desired.kubernetes:
        problems.append(f"kube-apiserver serves {api}, want {desired.kubernetes}")

    found = {c: 0 for c in CONTROL_PLANE_COMPONENTS}
    for pod in pods:
        name = pod.get("metadata", {}).get("name", "")
        component = next((c for c in CONTROL_PLANE_COMPONENTS if name.startswith(c + "-")), None)
        if component is None:
            continue
        found[component] += 1
        phase = pod.get("status", {}).get("phase")
        ready = _condition(pod, "Ready")
        if phase != "Running" or not ready or ready.get("status") != "True":
            problems.append(f"pod {name} is not Running and Ready")
        for container in pod.get("spec", {}).get("containers", []) or []:
            if container.get("name") != component:
                continue
            tag = Version.try_parse(_image_tag(container.get("image", "")))
            if tag is None:
                problems.append(f"pod {name}: can't read version from image {container.get('image')!r}")
            elif tag != desired.kubernetes:
                problems.append(f"pod {name} runs {tag}, want {desired.kubernetes}")
    for component, count in found.items():
        if count == 0:
            problems.append(f"no {component} pods found in kube-system")
    return problems


def check_tuppr(kind: str, cr: Optional[dict], desired: Desired, now: dt.datetime, min_soak: dt.timedelta) -> list[str]:
    label = "TalosUpgrade" if kind == TALOS else "KubernetesUpgrade"
    if cr is None:
        return [f"{label}/cluster not found"]
    problems: list[str] = []
    want = desired.version(kind)
    spec_raw = (cr.get("spec", {}).get(kind, {}) or {}).get("version")
    spec = Version.try_parse(spec_raw)
    if spec != want:
        problems.append(f"{label} spec in the cluster is {spec_raw}, base branch says {want} (Flux hasn't reconciled yet)")
    status = cr.get("status", {}) or {}
    gen = cr.get("metadata", {}).get("generation")
    if status.get("observedGeneration") != gen:
        problems.append(f"{label} status is stale (observedGeneration {status.get('observedGeneration')} != generation {gen})")
    phase = status.get("phase")
    if phase != "Completed":
        msg = status.get("message") or status.get("lastError") or ""
        problems.append(f"{label} phase is {phase or 'unset'}, want Completed" + (f": {msg}" if msg else ""))
    if kind == TALOS:
        if status.get("failedNodes"):
            names = ", ".join(n.get("nodeName", "?") for n in status["failedNodes"])
            problems.append(f"{label} has failed nodes: {names}")
        if status.get("rebootingNodes"):
            problems.append(f"{label} still has nodes rebooting")
    else:
        current = Version.try_parse(status.get("currentVersion"))
        if current != want:
            problems.append(f"{label} reports current version {status.get('currentVersion')}, want {want}")
    completed = parse_time(status.get("completedAt"))
    if phase == "Completed" and completed is not None and now - completed < min_soak:
        left = int((min_soak - (now - completed)).total_seconds() // 60) + 1
        problems.append(f"{label} completed at {completed.isoformat()}, soaking for another {left} min")
    return problems


def check_etcd(cm: Optional[dict], now: dt.datetime, max_age: dt.timedelta) -> list[str]:
    if cm is None:
        return ["etcd-health ConfigMap not found (is etcd-health-watcher running?)"]
    data = cm.get("data", {}) or {}
    problems: list[str] = []
    if data.get("healthy") != "true":
        problems.append(f"etcd-health reports unhealthy: {data.get('detail', '').strip() or 'no detail'}")
    checked = parse_time(data.get("checkedAt"))
    if checked is None:
        problems.append("etcd-health has no checkedAt timestamp")
    elif now - checked > max_age:
        problems.append(f"etcd-health is stale (last checked {checked.isoformat()})")
    return problems


# --------------------------------------------------------------------------
# Timing
# --------------------------------------------------------------------------


@dataclasses.dataclass
class Window:
    start: dt.datetime
    end: dt.datetime


def last_window_start(now_local: dt.datetime, start_hour: int) -> dt.datetime:
    today = now_local.replace(hour=start_hour, minute=0, second=0, microsecond=0)
    return today if now_local >= today else today - dt.timedelta(days=1)


def timing_problems(
    now: dt.datetime,
    cfg: Config,
    last_upgrade_merge: Optional[dt.datetime],
) -> list[str]:
    """Merges are only allowed between windows, not too close to the next one,
    and at most once per window (nothing merged since the last one began)."""
    tz = ZoneInfo(cfg.timezone)
    now_local = now.astimezone(tz)
    start = last_window_start(now_local, cfg.window_start_hour)
    end = start + dt.timedelta(hours=cfg.window_duration_hours)
    next_start = start + dt.timedelta(days=1)
    problems: list[str] = []
    if start <= now_local < end:
        problems.append(f"inside the maintenance window ({start:%H:%M}-{end:%H:%M} {cfg.timezone})")
    elif next_start - now_local < dt.timedelta(minutes=cfg.blackout_before_window_minutes):
        problems.append(
            f"within {cfg.blackout_before_window_minutes} min of the next maintenance window ({next_start:%H:%M} {cfg.timezone})"
        )
    if last_upgrade_merge is not None and last_upgrade_merge >= start:
        problems.append(
            f"an upgrade was already merged at {last_upgrade_merge.astimezone(tz):%Y-%m-%d %H:%M} since the last window began; one per night"
        )
    return problems


# --------------------------------------------------------------------------
# Candidate PRs
# --------------------------------------------------------------------------


@dataclasses.dataclass
class Candidate:
    number: int
    title: str
    head_sha: str
    kind: Optional[str] = None
    target: Optional[Version] = None
    problems: list[str] = dataclasses.field(default_factory=list)

    @property
    def eligible(self) -> bool:
        return self.kind is not None and self.target is not None and not self.problems


def classify_files(files: Iterable[str], cfg: Config) -> tuple[Optional[str], Optional[str]]:
    """(kind, problem). kind None and problem None means not an upgrade PR."""
    files = set(files)
    touches = [k for k in KINDS if cfg.cr_path(k) in files]
    if len(touches) == 2:
        return None, "changes both the Talos and Kubernetes versions; they must go on separate nights"
    if not touches:
        return None, None
    return touches[0], None


_KUBECTL_IMAGE_RE = re.compile(r"docker\.io/alpine/k8s:(v?\d+\.\d+\.\d+)")


def kubectl_image_problem(files: list[dict], target: Version) -> Optional[str]:
    """A Kubernetes upgrade must move docker.io/alpine/k8s (the kubectl image
    used by the tuppr helpers) to the same version as the kubelet, in the
    same PR. Renovate groups the two, but alpine/k8s usually publishes a
    day or so after kubelet, so the PR first shows up with only kubelet
    bumped and gains the alpine/k8s bump on a later Renovate run. Hold it
    until then.

    Renovate rewrites every occurrence of a dependency in one PR, so the
    diff alone shows whether the bump is complete."""
    added: list[str] = []
    removed = 0
    for f in files:
        patch = f.get("patch")
        if patch is None:
            if f["filename"].endswith((".yaml", ".yml")):
                return f"can't read the diff of {f['filename']} to check the alpine/k8s bump"
            continue
        for line in patch.splitlines():
            if line.startswith(("+++", "---")):
                continue
            for raw in _KUBECTL_IMAGE_RE.findall(line):
                if line.startswith("+"):
                    added.append(raw)
                elif line.startswith("-"):
                    removed += 1
    if not added:
        return f"waiting for docker.io/alpine/k8s {target}: the PR only bumps kubelet so far"
    wrong = sorted({str(Version.try_parse(a) or a) for a in added if Version.try_parse(a) != target})
    if wrong:
        return f"PR moves docker.io/alpine/k8s to {', '.join(wrong)}, but kubelet to {target}; both must match"
    if removed != len(added):
        return f"PR bumps {len(added)} docker.io/alpine/k8s reference(s) but replaces {removed}; expected every one to move"
    return None


def kubectl_head_problem(texts: dict[str, Optional[str]], target: Version) -> Optional[str]:
    """Check the PR's head commit, not just its diff: every docker.io/alpine/k8s
    reference in the known files must be at the target version. Catches a PR
    that bumps only some of the references (the diff check alone only proves
    the references it touches were all moved)."""
    for path, text in texts.items():
        if text is None:
            return f"{path} not found on the PR, can't verify its docker.io/alpine/k8s version"
        tags = _KUBECTL_IMAGE_RE.findall(text)
        if not tags:
            return f"{path} has no docker.io/alpine/k8s reference on the PR; update KUBECTL_IMAGE_PATHS if it moved"
        stale = sorted({t for t in tags if Version.try_parse(t) != target})
        if stale:
            return f"{path} still has docker.io/alpine/k8s {', '.join(stale)} on the PR, want {target}"
    return None


_TALOS_DEFAULT_K8S_RE = re.compile(r'^\s*DefaultKubernetesVersion\s*=\s*"(\d+\.\d+\.\d+)"', re.M)


def talos_support_problem(constants: str, talos: Version, target: Version) -> Optional[str]:
    """A Talos release supports Kubernetes minors up to the one it ships as
    DefaultKubernetesVersion. Its talosctl refuses to go past that
    ("unsupported upgrade path 1.37->1.38"), so merging early leaves tuppr
    failing every night and this gate blocked on the version it never
    reaches - including blocked from merging the Talos PR that would fix it."""
    m = _TALOS_DEFAULT_K8S_RE.search(constants)
    if not m:
        return f"can't find DefaultKubernetesVersion in the Talos {talos} source"
    newest = Version.parse(m.group(1))
    if (target.major, target.minor) > (newest.major, newest.minor):
        return (
            f"Talos {talos} only supports Kubernetes up to v{newest.major}.{newest.minor}, "
            f"not {target}; upgrade Talos first"
        )
    return None


def evaluate_candidate(
    cand: Candidate,
    desired: Desired,
    cr_text: str,
    talconfig_text: str,
    talconfig_base_text: str,
    pr: dict,
    checks_problem: Optional[str],
    files: Optional[list[dict]] = None,
    kubectl_head_texts: Optional[dict[str, Optional[str]]] = None,
) -> None:
    kind = cand.kind
    assert kind is not None
    try:
        cand.target = parse_cr_version(cr_text)
    except ValueError as e:
        cand.problems.append(f"can't read target version: {e}")
        return
    p = step_problem(desired.version(kind), cand.target)
    if p:
        cand.problems.append(p)
    if kind == KUBERNETES:
        p = kubectl_image_problem(files or [], cand.target)
        if p:
            cand.problems.append(p)
        elif kubectl_head_texts is not None:
            p = kubectl_head_problem(kubectl_head_texts, cand.target)
            if p:
                cand.problems.append(p)
    try:
        tc = parse_talconfig(talconfig_text)
        tc_version = tc.talos if kind == TALOS else tc.kubernetes
        if tc_version != cand.target:
            cand.problems.append(f"talconfig.yaml on the PR says {tc_version}, CR says {cand.target}")
        # Compare against the PR's own base commit, not the current base
        # branch: a PR that's simply behind main isn't changing the other
        # version, and a 3-way merge keeps main's value.
        other = KUBERNETES if kind == TALOS else TALOS
        base_tc = parse_talconfig(talconfig_base_text)
        tc_other = tc.kubernetes if kind == TALOS else tc.talos
        base_other = base_tc.kubernetes if kind == TALOS else base_tc.talos
        if tc_other != base_other:
            cand.problems.append(f"PR also changes talconfig's {other} version ({base_other} -> {tc_other})")
    except ValueError as e:
        cand.problems.append(f"can't read talconfig.yaml on the PR: {e}")
    if pr.get("draft"):
        cand.problems.append("PR is a draft")
    if pr.get("mergeable") is not True:
        cand.problems.append(f"GitHub says the PR isn't mergeable (mergeable={pr.get('mergeable')})")
    state = pr.get("mergeable_state")
    if state not in ("clean", "has_hooks", "unstable"):
        cand.problems.append(f"PR mergeable_state is {state}")
    if checks_problem:
        cand.problems.append(checks_problem)


def checks_problem(check_runs: list[dict], statuses: list[dict]) -> Optional[str]:
    """Problem with the head commit's CI, or None if everything finished green."""
    bad: list[str] = []
    pending: list[str] = []
    for run in check_runs:
        name = run.get("name", "?")
        if run.get("status") != "completed":
            pending.append(name)
        elif run.get("conclusion") not in ("success", "neutral", "skipped"):
            bad.append(f"{name}={run.get('conclusion')}")
    # Combined-status API returns the latest status per context.
    for st in statuses:
        name = st.get("context", "?")
        if st.get("state") == "pending":
            pending.append(name)
        elif st.get("state") != "success":
            bad.append(f"{name}={st.get('state')}")
    if bad:
        return "failing checks: " + ", ".join(sorted(bad))
    if pending:
        return "checks still running: " + ", ".join(sorted(pending))
    return None


def apply_kind_order(cands: list[Candidate], cfg: Config) -> None:
    """Enforce the kind order strictly: while any PR of the preferred kind
    (Talos, by default) is open, PRs of the other kind wait, even if the
    preferred one is temporarily ineligible (CI running, soaking, held). An
    upgrade PR that can't merge therefore holds the queue and shows up in
    the status ConfigMap, instead of letting a later step jump ahead."""
    first = KUBERNETES if cfg.kind_order == "kubernetes-first" else TALOS
    ahead = sorted(c.number for c in cands if c.kind == first)
    if not ahead:
        return
    refs = ", ".join(f"#{n}" for n in ahead)
    for c in cands:
        if c.kind is not None and c.kind != first:
            c.problems.append(f"waiting for open {first} PR {refs} to merge first")


def choose(cands: list[Candidate], cfg: Config) -> Optional[Candidate]:
    """The preferred kind's lowest eligible version. Call apply_kind_order
    first so the other kind is held while a preferred-kind PR is open."""
    eligible = [c for c in cands if c.eligible]
    if not eligible:
        return None
    order = [KUBERNETES, TALOS] if cfg.kind_order == "kubernetes-first" else [TALOS, KUBERNETES]
    eligible.sort(key=lambda c: (order.index(c.kind), c.target, c.number))
    return eligible[0]


# --------------------------------------------------------------------------
# HTTP clients
# --------------------------------------------------------------------------


class HTTPError(Exception):
    def __init__(self, status: int, url: str, body: str):
        super().__init__(f"HTTP {status} for {url}: {body[:300]}")
        self.status = status


def _request(
    method: str,
    url: str,
    headers: dict,
    body: Any = None,
    context: Optional[ssl.SSLContext] = None,
    raw: bool = False,
) -> Any:
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers = {**headers, "Content-Type": headers.get("Content-Type", "application/json")}
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20, context=context) as resp:
            payload = resp.read().decode()
    except urllib.error.HTTPError as e:
        raise HTTPError(e.code, url, e.read().decode(errors="replace")) from None
    if raw:
        return payload
    return json.loads(payload) if payload else None


class GitHub:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.base = f"{cfg.github_api}/repos/{cfg.github_repo}"

    def _headers(self, accept: str = "application/vnd.github+json") -> dict:
        h = {
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "upgrade-gate",
        }
        if self.cfg.github_token:
            h["Authorization"] = f"Bearer {self.cfg.github_token}"
        return h

    def get(self, endpoint: str, /, **params: Any) -> Any:
        qs = ("?" + urllib.parse.urlencode(params)) if params else ""
        return _request("GET", f"{self.base}{endpoint}{qs}", self._headers())

    def file(self, path: str, ref: str) -> str:
        url = f"{self.base}/contents/{urllib.parse.quote(path)}?ref={urllib.parse.quote(ref, safe='')}"
        return _request("GET", url, self._headers("application/vnd.github.raw+json"), raw=True)

    def talos_constants(self, talos: Version) -> str:
        """Talos's constants.go at the given release, from the public repo."""
        url = f"{self.cfg.github_api}/repos/siderolabs/talos/contents/pkg/machinery/constants/constants.go?ref={talos}"
        return _request("GET", url, self._headers("application/vnd.github.raw+json"), raw=True)

    def open_prs(self) -> list[dict]:
        return self.get("/pulls", state="open", base=self.cfg.base_branch, per_page=100)

    def pr(self, number: int, attempts: int = 4, delay: float = 3.0) -> dict:
        # GitHub computes mergeability lazily: the first fetch after a push
        # often says mergeable=null while a background job runs.
        for i in range(attempts):
            pr = self.get(f"/pulls/{number}")
            if pr.get("mergeable") is not None or i == attempts - 1:
                return pr
            time.sleep(delay)
        return pr

    def pr_files(self, number: int) -> list[dict]:
        """[{filename, patch}] - patch is the unified diff, absent for
        binary or very large files."""
        files: list[dict] = []
        page = 1
        while True:
            batch = self.get(f"/pulls/{number}/files", per_page=100, page=page)
            files.extend({"filename": f["filename"], "patch": f.get("patch")} for f in batch)
            if len(batch) < 100:
                return files
            page += 1

    def check_runs(self, sha: str) -> list[dict]:
        return self.get(f"/commits/{sha}/check-runs", per_page=100).get("check_runs", [])

    def statuses(self, sha: str) -> list[dict]:
        return self.get(f"/commits/{sha}/status").get("statuses", [])

    def merge_base(self, head_sha: str) -> str:
        cmp = self.get(f"/compare/{urllib.parse.quote(self.cfg.base_branch, safe='')}...{head_sha}")
        return cmp["merge_base_commit"]["sha"]

    def last_commit_time(self, path: str) -> Optional[dt.datetime]:
        commits = self.get("/commits", path=path, sha=self.cfg.base_branch, per_page=1)
        if not commits:
            return None
        return parse_time(commits[0]["commit"]["committer"]["date"])

    def merge(self, number: int, sha: str, title: str) -> dict:
        body = {"sha": sha, "merge_method": self.cfg.merge_method}
        if self.cfg.merge_method == "squash":
            body["commit_title"] = f"{title} (#{number})"
        return _request("PUT", f"{self.base}/pulls/{number}/merge", self._headers(), body)


class Kube:
    SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"

    def __init__(self) -> None:
        host = os.environ.get("KUBERNETES_SERVICE_HOST", "kubernetes.default.svc")
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        self.base = f"https://{host}:{port}"
        self.ctx = ssl.create_default_context(cafile=f"{self.SA_DIR}/ca.crt")

    def _headers(self) -> dict:
        with open(f"{self.SA_DIR}/token") as f:
            token = f.read().strip()
        return {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    def get(self, path: str, missing_ok: bool = False) -> Any:
        try:
            return _request("GET", self.base + path, self._headers(), context=self.ctx)
        except HTTPError as e:
            if missing_ok and e.status == 404:
                return None
            raise

    def apply_configmap(self, namespace: str, name: str, data: dict[str, str]) -> None:
        body = {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {
                "name": name,
                "namespace": namespace,
                "labels": {"app.kubernetes.io/name": "upgrade-gate"},
            },
            "data": data,
        }
        url = f"{self.base}/api/v1/namespaces/{namespace}/configmaps/{name}?fieldManager=upgrade-gate&force=true"
        _request(
            "PATCH",
            url,
            {**self._headers(), "Content-Type": "application/apply-patch+yaml"},
            body,
            context=self.ctx,
        )


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


@dataclasses.dataclass
class Result:
    decision: str  # merged | would-merge | blocked | nothing-to-do
    reasons: list[str]
    desired: Optional[Desired] = None
    candidates: list[Candidate] = dataclasses.field(default_factory=list)
    chosen: Optional[Candidate] = None

    def to_configmap(self, now: dt.datetime, cfg: Config) -> dict[str, str]:
        data = {
            "checkedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "decision": self.decision,
            "dryRun": str(cfg.dry_run).lower(),
            "reasons": "\n".join(self.reasons) if self.reasons else "",
        }
        if self.desired:
            data["desiredTalos"] = str(self.desired.talos)
            data["desiredKubernetes"] = str(self.desired.kubernetes)
        if self.chosen:
            data["pr"] = f"#{self.chosen.number} {self.chosen.title}"
        data["candidates"] = "\n".join(
            f"#{c.number} {c.kind} {c.target or '?'}: " + ("eligible" if c.eligible else "; ".join(c.problems))
            for c in self.candidates
        )
        return data


def run(cfg: Config, gh: GitHub, kube: Kube, now: dt.datetime) -> Result:
    base = cfg.base_branch
    desired, reasons = build_desired(
        gh.file(cfg.talos_cr_path, base),
        gh.file(cfg.kubernetes_cr_path, base),
        gh.file(cfg.talconfig_path, base),
    )

    # Cluster state.
    nodes = kube.get("/api/v1/nodes").get("items", [])
    version = kube.get("/version") or {}
    pods = kube.get("/api/v1/namespaces/kube-system/pods").get("items", [])
    talos_cr = kube.get(f"/apis/tuppr.home-operations.com/v1alpha1/talosupgrades/{cfg.tuppr_cr_name}", missing_ok=True)
    k8s_cr = kube.get(f"/apis/tuppr.home-operations.com/v1alpha1/kubernetesupgrades/{cfg.tuppr_cr_name}", missing_ok=True)
    etcd = kube.get(f"/api/v1/namespaces/{cfg.namespace}/configmaps/{cfg.etcd_health_configmap}", missing_ok=True)

    soak = dt.timedelta(minutes=cfg.min_soak_minutes)
    reasons += check_nodes(nodes, desired)
    reasons += check_control_plane(pods, version.get("gitVersion"), desired)
    reasons += check_tuppr(TALOS, talos_cr, desired, now, soak)
    reasons += check_tuppr(KUBERNETES, k8s_cr, desired, now, soak)
    reasons += check_etcd(etcd, now, dt.timedelta(seconds=cfg.etcd_health_max_age_seconds))

    last = {k: gh.last_commit_time(cfg.cr_path(k)) for k in KINDS}
    known = [t for t in last.values() if t is not None]
    last_time = max(known) if known else None
    reasons += timing_problems(now, cfg, last_time)

    # Candidates are evaluated even when blocked, so the status ConfigMap
    # shows what would go next.
    cands: list[Candidate] = []
    for pr in gh.open_prs():
        cand = Candidate(number=pr["number"], title=pr["title"], head_sha=pr["head"]["sha"])
        files = gh.pr_files(cand.number)
        kind, problem = classify_files((f["filename"] for f in files), cfg)
        if kind is None and problem is None:
            continue
        cand.kind = kind
        if problem:
            cand.problems.append(problem)
            cands.append(cand)
            continue
        full = gh.pr(cand.number)  # list endpoint omits mergeable
        cand.head_sha = full["head"]["sha"]
        cp = checks_problem(gh.check_runs(cand.head_sha), gh.statuses(cand.head_sha))
        head_texts = None
        if kind == KUBERNETES:
            head_texts = {}
            for path in cfg.kubectl_image_paths:
                try:
                    head_texts[path] = gh.file(path, cand.head_sha)
                except HTTPError as e:
                    if e.status != 404:
                        raise
                    head_texts[path] = None
        evaluate_candidate(
            cand,
            desired,
            gh.file(cfg.cr_path(kind), cand.head_sha),
            gh.file(cfg.talconfig_path, cand.head_sha),
            gh.file(cfg.talconfig_path, gh.merge_base(cand.head_sha)),
            full,
            cp,
            files,
            head_texts,
        )
        if kind == KUBERNETES and cand.target is not None:
            # desired.talos is also the running version whenever a merge is
            # possible: check_nodes blocks otherwise.
            try:
                p = talos_support_problem(gh.talos_constants(desired.talos), desired.talos, cand.target)
            except (HTTPError, OSError) as e:
                p = f"can't check which Kubernetes versions Talos {desired.talos} supports: {e}"
            if p:
                cand.problems.append(p)
        cands.append(cand)

    apply_kind_order(cands, cfg)
    chosen = choose(cands, cfg)
    if reasons:
        return Result("blocked", reasons, desired, cands, chosen)
    if chosen is None:
        return Result("nothing-to-do", ["no eligible upgrade PR"], desired, cands)
    if cfg.dry_run or not cfg.github_token:
        why = "DRY_RUN is on" if cfg.dry_run else "no GITHUB_TOKEN"
        return Result("would-merge", [f"would merge #{chosen.number} ({why})"], desired, cands, chosen)
    gh.merge(chosen.number, chosen.head_sha, chosen.title)
    return Result("merged", [f"merged #{chosen.number}"], desired, cands, chosen)


def main() -> int:
    cfg = Config.from_env()
    now = dt.datetime.now(dt.timezone.utc)
    gh = GitHub(cfg)
    kube = Kube()
    try:
        result = run(cfg, gh, kube, now)
    except Exception as e:  # report, then fail the Job so it's visible
        result = Result("error", [f"{type(e).__name__}: {e}"])
    print(f"decision={result.decision} dry_run={cfg.dry_run}")
    for r in result.reasons:
        print(f"  - {r}")
    for c in result.candidates:
        print(f"  candidate #{c.number} {c.kind} {c.target or '?'}: {'eligible' if c.eligible else '; '.join(c.problems)}")
    try:
        kube.apply_configmap(cfg.namespace, cfg.status_configmap, result.to_configmap(now, cfg))
    except Exception as e:
        print(f"warning: couldn't write status ConfigMap: {e}", file=sys.stderr)
    return 1 if result.decision == "error" else 0


if __name__ == "__main__":
    sys.exit(main())
