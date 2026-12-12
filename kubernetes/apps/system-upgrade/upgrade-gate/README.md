# upgrade-gate

Merges the next Talos or Kubernetes upgrade PR only once the cluster has
fully landed the previous one, so tuppr's overnight window never gets two
upgrades at once.

An hourly CronJob (08:17–22:17 Sydney) runs `app/src/upgrade_gate.py`, which:

1. Reads the desired versions from `main` on GitHub: the tuppr
   `TalosUpgrade`/`KubernetesUpgrade` CRs and `talconfig.yaml` (and checks
   they agree).
2. Checks the cluster has landed them:
   - every node from `talconfig.yaml` exists, is Ready and not cordoned
   - every node's Talos version (`Talos (vX.Y.Z)` in `osImage`) and kubelet
     version match `main`
   - every `kube-apiserver`, `kube-controller-manager` and `kube-scheduler`
     static pod is Running/Ready on the right image tag, and `/version` agrees
   - both tuppr CRs have the `main` version in their spec (so Flux has
     reconciled), are `Completed`, have no failed or rebooting nodes, and
     finished at least `MIN_SOAK_MINUTES` ago
   - `etcd-health` (from etcd-health-watcher) says healthy and is fresh
3. Checks timing: not inside the 01:00–05:00 window, not within
   `BLACKOUT_BEFORE_WINDOW_MINUTES` of the next one, and nothing changed in
   either CR on `main` since the last window began (one upgrade per night).
4. Looks at open PRs that change `talosupgrade.yaml` or
   `kubernetesupgrade.yaml`. A PR is eligible only if it:
   - changes exactly one of them (a PR changing both is refused)
   - moves that version forward by at most one minor (any patch is fine)
   - keeps `talconfig.yaml` in step with the CR and leaves the other kind's
     version alone
   - for Kubernetes, also moves every `docker.io/alpine/k8s` image to the
     same version as the kubelet. Renovate groups the two, but alpine/k8s
     usually publishes later, so the PR first appears with only kubelet
     bumped (like #368) and is held until a later Renovate run adds the
     alpine/k8s bump. A PR where the two versions differ is refused. The
     gate also reads the files that pin the image on the PR head
     (`KUBECTL_IMAGE_PATHS`, defaults to the three current users) and
     refuses the PR if any reference there is still on the old version.
     Add a path to `KUBECTL_IMAGE_PATHS` if a new file starts using the
     image.
   - is mergeable, not a draft, with all checks finished green
5. If everything passes, squash-merges one eligible PR, pinned to the head
   SHA it checked. Talos PRs always go before Kubernetes PRs, lowest version
   first; Kubernetes only goes when no Talos PR is eligible. Set
   `KIND_ORDER=kubernetes-first` to flip that.

Every run writes its decision to a ConfigMap:

```sh
kubectl -n system-upgrade get cm upgrade-gate-status -o yaml
```

`decision` is one of `merged`, `would-merge`, `blocked`, `nothing-to-do` or
`error`; `reasons` lists every check that failed and `candidates` shows each
upgrade PR and why it is or isn't eligible. To run it now instead of waiting:

```sh
kubectl -n system-upgrade create job --from=cronjob/upgrade-gate upgrade-gate-manual
kubectl -n system-upgrade logs -f job/upgrade-gate-manual
```

## Turning it on

It ships with `DRY_RUN=true` and no token, so it only reports. GitHub's
anonymous API is enough to read this public repo (about 30 requests a run,
under the 60/hour anonymous limit).

1. Create a fine-grained personal access token at
   <https://github.com/settings/personal-access-tokens/new>:
   - Repository access: only `finnhartshorn/homelab-v3`
   - Permissions: **Contents: Read and write** and **Pull requests: Read and
     write** (Metadata: Read is added automatically)
2. Save it as a SOPS secret next to the CronJob:

   ```sh
   cat > kubernetes/apps/system-upgrade/upgrade-gate/app/secret.sops.yaml <<'YAML'
   ---
   apiVersion: v1
   kind: Secret
   metadata:
     name: upgrade-gate-github
   stringData:
     GITHUB_TOKEN: github_pat_REPLACE_ME
   YAML
   sops --encrypt --in-place kubernetes/apps/system-upgrade/upgrade-gate/app/secret.sops.yaml
   ```

   and uncomment `./secret.sops.yaml` in `app/kustomization.yaml`. (`ks.yaml`
   declares SOPS decryption itself, because its substitution-disabled label
   skips the cluster-wide patch that would otherwise add it.)
3. Watch a few runs in `upgrade-gate-status`. When the `would-merge`
   decisions look right, set `DRY_RUN` to `"false"` in `app/cronjob.yaml`.

If branch protection on `main` ever requires reviews, the merge call will be
refused; the gate reports that as an `error` and doesn't retry until the next
run.

## Tests

```sh
python3 -m unittest discover -s kubernetes/apps/system-upgrade/upgrade-gate/app/src -v
```

The `Upgrade Gate` workflow runs these on PRs that touch this directory.
