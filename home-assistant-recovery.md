# Home Assistant integration recovery

Tracking the failed integrations after restoring the Pi4 (HA OS) backup into
the in-cluster instance (HA 2026.11.2, `home-assistant` namespace).

Source: `/config/home-assistant.log` and `/config/.storage/core.config_entries`,
23 Nov 2026 ~10:31 AEDT.

## Root causes

1. **No Supervisor.** The backup comes from HA OS. In-cluster there is no
   Supervisor, so `hassio` fails with `Missing SUPERVISOR environment variable`.
   Everything that depends on it fails as a cascade: `backup`, `usb`,
   `bluetooth`, `cloud`, `esphome`, `bluetooth_adapters`, `ibeacon`,
   `homeassistant_hardware`, `homeassistant_connect_zbt2`, `raspberry_pi`,
   `otbr`, `hass_dyson`, and even `default_config`.
2. **Dead add-on hostnames.** Config entries point at `core-*` add-on hostnames
   that only exist under HA OS (`core-matter-server`, `core-piper`,
   `core-whisper`, `core-openthread-border-router`). The equivalent services
   already run in this cluster under different names.
3. **Pi4 hardware.** The Nabu Casa ZBT-2 (Thread/Zigbee) dongle, the onboard
   Bluetooth adapter and the Pi power checker belonged to the old host.
4. **No mDNS discovery.** The pod is not on the host network, so zeroconf/SSDP
   discovered integrations (Cast, ESPHome, IPP) cannot rediscover devices.

> **Confirmed (23 Nov, 10:47 AEDT):** the trigger was the three config entries
> with `source: hassio` (Wyoming Piper, Wyoming Whisper, OTBR). Removing them
> cleared the whole `hassio` cascade. Backup of the pre-change file:
> `/config/core.config_entries.bak-pre-hassio-fix` (in the pod). Piper, Whisper
> and OTBR still need re-adding by host; see their rows.

## Tracker

Status: `[ ]` todo, `[x]` done, `[-]` dropped on purpose.

| Done | Integration | Symptom | Cause | Fix |
| --- | --- | --- | --- | --- |
| [x] | `hassio` | `Missing SUPERVISOR environment variable` | `source: hassio` entries (Piper, Whisper, OTBR) pulled it in | Removed the three entries. Verified: error and cascade gone. |
| [x] | `backup` | dependency `hassio` failed | Cascade | Should recover once `hassio` stops being required. Then configure a backup location (Longhorn/NFS or HA Cloud). |
| [x] | `usb` | dependency `hassio` failed | Cascade | Same. Needs the USB device actually visible in the pod (see ZBT-2). |
| [x] | `bluetooth` (bcm43438 entry) | dependency `usb` failed | Pi4 onboard adapter is gone | Deleted 23 Nov (verified). |
| [x] | `cloud` | dependency `backup` failed | Cascade | Should recover with `backup`. Re-check subscription login. |
| [x] | `default_config` | `Setup failed for dependencies: bluetooth, cloud, usb` | Cascade | Should clear once the above recover. |
| [x] | `esphome` (Home Assistant Voice 0a88fc, `192.168.1.232:6053`) | Was `Errno 113` (device offline) | Device was off | Back online 23 Nov. Assistant select = Full local assistant (`stt.faster_whisper` + `tts.piper`, in-cluster). Voice response confirmed. Optional: Whisper runs `tiny-int8`, consider a larger model. |
| [x] | `bluetooth_adapters`, `ibeacon` | dependency chain `bluetooth`/`esphome` | Cascade | Delete the iBeacon Tracker entry unless BT is restored. |
| [ ] | `gardena_bluetooth` (ignored entry) | none seen | Needs Bluetooth | Decide whether to keep the ignore entry. |
| [x] | `hass_dyson` custom component (account + Master bedroom) | `Setup failed for custom integration 'hass_dyson'`, dependency `bluetooth` | Custom integration declares `bluetooth` as a dependency | Recovers with Bluetooth. If BT is dropped, edit its `manifest.json` in `/config/custom_components/hass_dyson` or check upstream for a BT-optional release. |
| [x] | `wyoming` Piper | host `core-piper` | Add-on hostname | Delete and re-add as `piper:10200` (Service `piper`, same namespace). |
| [x] | `wyoming` Whisper | host `core-whisper` | Add-on hostname | Delete and re-add as `home-assistant-whisper:10300`. |
| [ ] | `matter` | Server had **0 nodes** after restore | Fabric lived in the HA OS add-on storage, not in the core backup. Devices belonged to the old fabric. | Re-adding devices by hand via the phone app. Alpstuga done. GRILLPLATS plug still to do. See the Matter section. |
| [x] | `homeassistant_connect_zbt2`, `homeassistant_hardware` | dependency `usb`/`hassio` | ZBT-2 moved to node3 | Dongle on node3 (OTBR option a). Both entries deleted 23 Nov (verified). |
| [x] | `otbr` (OpenThread Border Router) | Was url `http://core-openthread-border-router:8081` | Add-on hostname | Replaced by the standalone OTBR on node3 at `http://otbr:8081`. Thread panel shows the border router. |
| [x] | `thread` | none | Needed an OTBR | Preferred dataset `ha-thread-823e` is identical to the OTBR's active dataset. Credentials synced to the phone. Thread commissioning verified (Alpstuga). |
| [x] | `raspberry_pi` | dependency `homeassistant_hardware` | Not a Pi | Delete the entry. |
| [x] | `rpi_power` | `Under-voltage monitoring is not supported on this device` | Not a Pi | Deleted 23 Nov (verified). |
| [ ] | `webostv` (LG OLED55C1PTB, `192.168.1.133`) | `Device ... is unavailable` | Possibly just the TV being off | Turn the TV on and reload. If still failing, check Wake-on-LAN and the pairing key. |
| [ ] | `cast` (Google Cast) | no error | Needed mDNS | `hostNetwork` now on and two Chromecasts are visible over mDNS. Test casting. |
| [ ] | `ipp` (EPSON ET-2850, `192.168.1.190`) | no error | Static IP, likely fine | Verify. |
| [ ] | `reolink` (`192.168.1.75`) | no error | Static IP, likely fine | Verify, including doorbell push events. |
| [ ] | `androidtv_remote` (Living Room TV, ignored) | none | Ignored entry | Verify the intent. |
| [x] | `influxdb` (`https://telegraf.finnethen.com`) + `influxdb:` in `configuration.yaml` | none | n/a | Verified 23 Nov: rows landing in Postgres `telegraf.public.homeassistant` (latest 02:21 UTC). Matter entities have no data since 21 Nov ~10:00 UTC. |
| [ ] | `mobile_app` (3 devices), `trmnl`, `marketplace`, `met`, `sun`, `go2rtc` | none seen | n/a | Verify. Phones may need to reconnect to the new URL. |

## Cross-cutting items

- [x] `hostNetwork: true` + `dnsPolicy: ClusterFirstWithHostNet` for the HA pod,
  unpinned (done, `7231ffd`). Verified from the pod: mDNS sees the OTBR
  (`_meshcop._udp`), Chromecasts, Matter, ESPHome and the printer.
  Multus/macvlan was the heavier alternative and was not needed. The pinned image and chart values live in
  `kubernetes/apps/automation/home-assistant/app/helmrelease.yaml`.
- [ ] Check `http` proxy settings in `.storage/http` survived the restore
  (`use_x_forwarded_for`, `trusted_proxies: 10.69.0.0/16`). A 400 through
  `homeassistant.${SECRET_DOMAIN}` means they did not.
- [ ] Update mobile app URLs and any external integrations that referenced the
  Pi4 address (`192.168.1.231`).
- [ ] Note: `Recorder ... sqlite3 database was not shutdown cleanly` in the log
  came from a hard kill during setup and is harmless.

## Matter: re-add devices

Cluster Matter server had a fresh fabric (created 22 Nov 23:03, `Found 0 nodes`).
Decision: re-add devices manually rather than migrate the old registry.
Names, entity IDs and areas are HA registry data, so they are new.

- [x] Deleted the orphaned old Matter devices (2x ALPSTUGA, GRILLPLATS Plug).
- [x] Thread commissioning fix: the Matter server runs on the host network and
  was on node2, which has no IPv6 route to the Thread prefix
  (`fd07:f552:728e:1::/64`), so PASE failed with `ENETUNREACH`. Only node3 has the
  OTBR sysctls (`accept_ra=2`, `accept_ra_rt_info_max_plen=64`) and a `wpan0`
  route. Pinned the Matter server to node3 (`b6e92de`). The Matter server now
  also auto-registers the OTBR REST endpoint.
  - Trade-off: Matter server and OTBR now both depend on node3. The alternative
    is applying the OTBR sysctls to node2 as well (needs the Talos genconfig fix).
- [x] Alpstuga air quality monitor re-added. Entity IDs are the plain
  `sensor.alpstuga_air_quality_monitor_*` names, and rows land in Postgres under
  the same `entity_id` values with identical units/classes, so Grafana
  `air-quality.json` works unchanged. Gap in the series 21 Nov 09:57 to 23 Nov
  09:40 UTC while it was offline. Old `_2` series stopped on 21 Nov.
- [x] Zemismart Roller Shade Driver (blinds) added. HA up/down was reversed;
  the HA "Reverse motor direction" switch only flipped the remote. Fixed by
  changing the motor direction on the remote itself, so no template cover is
  needed.
- [ ] Re-add the GRILLPLATS Plug (delete the old device first if still listed).
- [ ] Name each device and set its area right after adding.
- [ ] Fix automations/scripts/dashboards that referenced old entity IDs.
- Postgres export is keyed on the `entity_id` text column (no foreign keys), so
  deleting devices does not break it. Old history stays under the old IDs.
- [ ] Pi4 is powered down. If it is brought up for any reason, power it off
  again afterwards, because it writes to the same InfluxDB/Telegraf endpoint.

## Thread / OTBR (option 1: ZBT-2 on node3)

- [x] ZBT-2 plugged into node3 (service tag `7TPM8T2`). Verified live:
  `/dev/serial/by-id/usb-Nabu_Casa_ZBT-2_DCB4D90E68C8-if00 -> ttyACM0`, mode
  `0660`, so the node3 udev patch is applied.
- [x] Apply the node3 sysctl patch (done, `afed233`) (`patches/node3/machine-sysctls-otbr.yaml`,
  already listed in `talconfig.yaml`, uncommitted). Dry-run diff reviewed: only
  `+` lines for `ipv6.forwarding=1`, `accept_ra=2`, `accept_ra_rt_info_max_plen=64`,
  no reboot. Needs the generation workaround below, then `apply-config` and
  commit.
- [x] Commit and push the OTBR manifests (done, `2014ffc`, Service `e91e4b7`) (`home-assistant/otbr/`, uncommitted).
  Pinned to node3; Home Assistant itself stays unpinned.
- [x] OpenThread Border Router integration added at `http://otbr:8081`
  (Service in front of the host-network pod). OTBR is `router`, network
  `ha-thread-823e`, 3 routers. Thread panel lists it and Matter-over-Thread
  commissioning works (Alpstuga).
- [ ] (old note) Re-add the OpenThread Border Router integration at
  `http://192.168.1.201:8081`, then the Thread integration. Check Matter over
  Thread devices.
- [ ] Verify `FLOW_CONTROL` (starts at 0) and decide whether to enable
  `FIREWALL`/`NAT64` (both start at 0 so the container does not rewrite
  node3's host iptables, which Cilium owns).
- [x] `homeassistant_connect_zbt2` entry deleted.

## Repo: talhelper config generation is broken

- [ ] `talhelper genconfig` fails on a clean checkout (talhelper 3.1.13 to
  3.1.17, all the same). `talosVersion: v1.14.x` makes talhelper emit the Talos
  1.14 standalone config documents, which conflict with the v1alpha1 fields our
  patches set: `.machine.network.nameservers`, `.cluster.controllerManager`,
  `.cluster.scheduler`, `.machine.cluster.proxy`. The
  `admission-controller-patch.yaml` delete also fails (`lookup failed`), as
  that field is not in the 1.14 base config. Renovate bumped `talosVersion` and
  tuppr upgraded the nodes, but configs were never regenerated.
  - Workaround used for the node3 dry-run (scratch copy only): set
    `talosVersion: v1.13.10` and `kubernetesVersion: 1.36.4`, run
    `genconfig`, then `sed` the generated node file back to the live versions
    (`:v1.36.4` -> `:v1.37.1`, installer `:v1.13.10` -> `:v1.14.1`). The
    dry-run diff then shows only the intended change.
  - Proper fix: migrate the patches to the 1.14 documents (resolver,
    controller-manager, scheduler, kube-proxy), drop the admission patch, and
    dry-run each node, since every node's config changes shape. Update
    CLAUDE.md afterwards if the process changes.
