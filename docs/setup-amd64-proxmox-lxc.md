# amd64 (Proxmox VE LXC) 구축 가이드

Proxmox VE 호스트(Intel N100) 위의 Debian LXC 컨테이너에서 Waydroid 1.6.3 (LineageOS 20, Android 13, GAPPS) +
KitsuneMagisk Next(Zygisk) + GPhotosUnlimited **v4** + waydroid-viewer + gshare-sync를 구축한 순서입니다.
실측은 2026-12-19~20, CPU 2코어 / RAM 3 GB + swap 512 MB 구성에서 시작해 이후 **3코어 / 4 GB + 1 GB swap**으로 늘렸습니다.

> 표시: `<NAS_IP>` = NAS IP, `<NAS_EXPORT_PATH>` = NAS 사진 공유 export 경로(예: `/volume1/photo/Photos`), `<CT_IP>` = 컨테이너 LAN IP.

---

## 0. 권장 사양

| 항목 | 권장 | 이유 |
|---|---|---|
| CPU | **3코어** | 소프트웨어 렌더링(Android SurfaceFlinger, Photos 검색 인덱싱)이 2코어를 오래 잡습니다 |
| RAM | **4 GiB** + swap 1 GiB | 2코어/3 GB 시절 Android가 2.98–3.04 GB를 쓰며 한도에 붙었습니다 |
| rootfs | 16 GB | Waydroid 이미지 약 3.3 GB + Android 데이터 |
| features | `nesting=1` | LXC 안에서 Waydroid가 마운트/네임스페이스를 씁니다 |
| NAS | 호스트에서 NFSv4 `ro` 마운트 → LXC `mp0`로 전달 | 컨테이너 안에서 별도 NFS 클라이언트 설정 없이 같은 경로로 보입니다 |

- 실측 호스트: Intel N100 4코어, 15.7 GiB RAM. 컨테이너는 **privileged**(기본값) + `features: nesting=1` 구성입니다.
  unprivileged 컨테이너는 `binderfs`·`/dev/loop-control`·`/dev/fuse` 매핑에 uid/gid·cgroup 조정이 더 필요하며 이 문서에서는 검증하지 않았습니다.
- 이 구성(MJPEG 뷰어 + adb)은 `/dev/net/tun`이 필요 없습니다. VPN 앱 등 TUN이 필요하면
  `lxc.cgroup2.devices.allow: c 10:200 rwm` + `/dev/net/tun` 바인드 마운트를 추가하세요.

---

## 1. PVE 호스트 준비

### 1.1 binder 모듈

```bash
# 호스트에서
modprobe binder_linux devices=binder,hwbinder,vndbinder
lsmod | grep binder                 # binder_linux ... 
ls -l /dev/binderfs /dev/loop-control /dev/fuse

# 부팅 시 자동 로드를 원하면
echo "binder_linux" | sudo tee /etc/modules-load.d/binder.conf
echo "options binder_linux devices=binder,hwbinder,vndbinder" | sudo tee /etc/modprobe.d/binder.conf
```

호스트에 `/dev/binderfs`가 없다면 binderfs를 마운트합니다(예: `/etc/fstab`에 추가):

```bash
sudo mkdir -p /dev/binderfs
sudo mount -t binder binder /dev/binderfs
# /etc/fstab:  binder  /dev/binderfs  binder  defaults  0 0
```

### 1.2 NAS NFS 마운트 (읽기 전용)

```bash
sudo mkdir -p /mnt/nas-gshare
sudo mount -t nfs4 -o ro,vers=4.0 <NAS_IP>:<NAS_EXPORT_PATH> /mnt/nas-gshare
# fstab 예:
# <NAS_IP>:<NAS_EXPORT_PATH>  /mnt/nas-gshare  nfs4  ro,vers=4.0,_netdev,nofail  0 0
```

---

## 2. LXC 컨테이너 생성·설정

예: CTID 111, hostname `waydroid-gshare`, Debian 템플릿, `local-lvm`, 16 GB.

```bash
pct create 111 local:vztmpl/debian-*-standard_amd64.tar.zst \
  --hostname waydroid-gshare --ostype debian --arch amd64 \
  --cores 3 --memory 4096 --swap 1024 --rootfs local-lvm:16 \
  --net0 name=eth0,bridge=vmbr0,ip=dhcp,type=veth \
  --features nesting=1 --onboot 0
```

`/etc/pve/lxc/111.conf`에 아래 항목을 추가합니다 (실제 동작한 설정):

```ini
features: nesting=1
lxc.apparmor.profile: unconfined
# binderfs (char 510) / loop (block 7) / loop-control (misc 10:237) / fuse (misc 10:229)
lxc.cgroup2.devices.allow: c 510:* rwm
lxc.cgroup2.devices.allow: b 7:* rwm
lxc.cgroup2.devices.allow: c 10:237 rwm
lxc.cgroup2.devices.allow: c 10:229 rwm
lxc.mount.entry: /dev/binderfs dev/binderfs none bind,create=dir,optional 0 0
lxc.mount.entry: /dev/loop-control dev/loop-control none bind,create=file,optional 0 0
lxc.mount.entry: /dev/fuse dev/fuse none bind,create=file,optional 0 0
# NAS를 읽기 전용으로 통째로 전달
mp0: /mnt/nas-gshare,mp=/mnt/nas-gshare,ro=1
```

> `onboot: 0`은 구축·검증 중에는 꺼 두고, 운영으로 확정하면 `pct set 111 --onboot 1`로 켭니다.

```bash
pct start 111
pct exec 111 -- bash
```

---

## 3. 컨테이너 안: Waydroid 설치와 초기화

```bash
apt-get update && apt-get install -y curl gnupg
curl -fsSL --proto '=https' --tlsv1.2 https://repo.waydro.id/waydroid.gpg -o /usr/share/keyrings/waydroid.gpg
echo "deb [signed-by=/usr/share/keyrings/waydroid.gpg] https://repo.waydro.id/ bookworm main" \
  > /etc/apt/sources.list.d/waydroid.list       # 배포판 코드네임에 맞게(trixie/bookworm)
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y \
  waydroid weston pipewire wireplumber pipewire-pulse xwayland adb python3-pil nfs-common

waydroid init -s GAPPS -f        # x86_64 LineageOS 20 GAPPS 이미지 다운로드(수 분)
ls -lh /var/lib/waydroid/images/
```

`/var/lib/waydroid/waydroid.cfg`:

```ini
[waydroid]
arch = x86_64
vendor_type = MAINLINE
suspend_action = none
auto_adb = False
```

```bash
sed -i 's/^suspend_action = .*/suspend_action = none/' /var/lib/waydroid/waydroid.cfg
grep -nE 'arch|vendor_type|suspend_action|auto_adb' /var/lib/waydroid/waydroid.cfg
```

### 헤드리스 세션

```bash
install -m755 scripts/start-session.sh /root/start-session.sh
install -m644 systemd/waydroid-loop-devices.service systemd/waydroid-session.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now waydroid-loop-devices.service waydroid-session.service waydroid-container.service
systemctl is-active waydroid-container waydroid-session
waydroid status
```

### arm64와 다른 점 — 필수 패치 필요 여부

- `psi=1` 커널 인자: **amd64에는 해당 없음** (호스트 커널에 `/proc/pressure`가 이미 있음).
- `waydroid-net.sh` nftables 패치·`waydroid-nat-fix.sh`: PVE 커널에는 레거시 `ip_tables`가 있어 기본값으로 동작합니다.
  Google 로그인이 타임아웃되고 컨테이너에서 `ping 8.8.8.8`이 100 % loss이면 arm64 문서의 5장(nft 패치 + nat-fix)을 그대로 적용하세요.
- `suspend_action=none` 패치: Waydroid 1.6.3 소스는 같은 버전이므로 화면을 끈 뒤 컨테이너가 얼거나(`lxc-freeze`) adb가 멈추면
  `scripts/patches/apply-waydroid-suspend-patch.sh`를 적용하세요. 확인: `grep -c lxc-freeze /var/lib/waydroid/waydroid.log`.

---

## 4. adb 연결

```bash
adb start-server
mkdir -p /root/.local/share/waydroid/data/misc/adb
cp -f /root/.android/adbkey.pub /root/.local/share/waydroid/data/misc/adb/adb_keys
chown 1000:2000 /root/.local/share/waydroid/data/misc/adb/adb_keys
chmod 640 /root/.local/share/waydroid/data/misc/adb/adb_keys

adb connect 192.168.240.112:5555     # 컨테이너 안 eth0 주소 확인: waydroid shell -- ip -4 addr show eth0
adb devices
S=192.168.240.112:5555
adb -s $S shell settings put system screen_off_timeout 60000
adb -s $S shell settings put global stay_on_while_plugged_in 0
adb -s $S shell settings put secure screensaver_enabled 0
adb -s $S shell settings put secure sleep_timeout 30000
```

> 이 Waydroid/LineageOS 이미지에서는 `screen_off_timeout`이 와도 실제 슬립이 안 됩니다(0x4 DREAM→0x0 이지만 `mWakefulness=Awake`).
> 화면 끄기는 뷰어의 `AUTO_SLEEP_SECONDS`가 `input keyevent 223`(실패 시 26)으로 수행합니다.

---

## 5. Magisk — wsu(x86_64) + KitsuneMagisk Next + Zygisk

```bash
cd /var/tmp
curl -fsSL -O https://github.com/AmanCode22/waydroidsu/releases/download/v2.0.0/wsu-2.0.0-x86_64-linux.tar.gz
# sha256: ac88c9bfba218604cddf567172e9866b04a22237ba07d51205a6d34de1642515 (v2.0.0 x86_64)
tar xzf wsu-2.0.0-x86_64-linux.tar.gz
install -m755 wsu-2.0.0/wsu /usr/local/bin/wsu
wsu --version

curl -fsSL -o KitsuneMagisk-31024-app-release.apk \
  https://github.com/Jordan231111/KitsuneMagisk/releases/download/kitsune-canary-5869bd7f9612e1f07e7ec07420afb8f11b868cf6/app-release.apk
wsu install -y --apk /var/tmp/KitsuneMagisk-31024-app-release.apk --abi x86_64
wsu setup -y
wsu zygisk enable
wsu restart
wsu su -- magisk --zygisk-status     # builtin_enabled:true, injection_requested:true
```

> `wsu status`의 `zygisk: disabled` 줄은 wsu 표시 버그입니다(arm64와 동일). `magisk --zygisk-status` JSON으로 확인하세요.
> 이전에 쓰던 `waydroid_script install magisk`는 다운로드 링크가 죽어 있어 쓰지 않습니다.

---

## 6. GPhotosUnlimited **v4** (중요: v5는 x86_64 미지원)

**v5부터 `x86_64.so`가 제거**되어 amd64 Waydroid에서는 v4를 써야 합니다.

```bash
cd /var/tmp
curl -fsSL -o GPhotosUnlimited-v4.zip \
  https://github.com/Rev4N1/GPhotosUnlimited/releases/download/v4/GPhotosUnlimited-v4.zip
# v4: 269,424 B, zygisk/arm64-v8a.so·armeabi-v7a.so·x86.so·x86_64.so 포함 (마지막 x86_64 지원 버전)
wsu module install -y /var/tmp/GPhotosUnlimited-v4.zip
wsu restart
wsu module list          # unlimitedphotos v4 — 1 installed, 1 active
```

**v5를 설치하면** `zygisk/x86_64.so`가 없어 모듈이 로드되지 않고 스푸핑 문구도 뜨지 않습니다.

검증: Google 포토 실행 후 `logcat`에서 `FGP/Native`, `FGP/Java` 태그의 `MODEL → Pixel`, `FINGERPRINT → google/sailfish/...`,
`NEXUS_PRELOAD: false -> true`를 확인합니다(기본 `verboseLogs=0`이라 로그가 안 보이면 `/data/adb/modules/unlimitedphotos/fgp.prop`의
`verboseLogs=1` 후 재부팅).

---

## 7. Google 포토 + 불필요 앱 비활성화

Play 스토어(`com.android.vending`)가 활성 상태이므로 Google 계정으로 로그인해 Play 스토어에서 Google 포토를 설치합니다
(실측 버전 `8.4.0.1038368332`, base.apk 서명 인증서 DER SHA-256 `3d7a1223…994a` = arm64 APK와 동일).

설치 후 `scripts/debloat-apps.sh`로 불필요 앱을 비활성화합니다(Google 포토/GMS/GSF/Magisk/SystemUI 등 유지, 45개 안팎 비활성화).
**Play 스토어는 로그인·백업 ON 확인 전까지 끄지 마세요.** 확인 뒤에는 `waydroid shell -- pm disable-user --user 0 com.android.vending`(또는 `scripts/debloat-apps.sh --with-play-store`)로 끌 수 있습니다.

---

## 8. gshare-sync (컨테이너 안)

호스트 NFS 마운트가 `mp0`로 `/mnt/nas-gshare`에 보이므로 arm64와 같은 스크립트를 그대로 씁니다.

```bash
install -m755 scripts/gshare-sync.py /usr/local/bin/gshare-sync.py
mkdir -p /var/lib/gshare-sync
mkdir -p /root/.local/share/waydroid/data/media/0/DCIM/gshare
chown 1000:1023 /root/.local/share/waydroid/data/media/0/DCIM/gshare || true
chmod 755 /root/.local/share/waydroid/data/media/0/DCIM/gshare

install -m644 config/gshare-sync.conf.example /etc/gshare-sync.conf   # 선택 (없어도 기본값으로 동작)
install -m644 systemd/gshare-sync.service systemd/gshare-sync.timer /etc/systemd/system/
systemctl daemon-reload
# 로그인·백업 ON 전에는 켜지 말 것
```

- 상태 확인: `findmnt /mnt/nas-gshare` (ro로 보여야 함), `mount | grep DCIM/gshare | wc -l` (파일 단위 bind mount 수)
- 스캔 로그: `journalctl -u gshare-sync.service -n 20 --no-pager`
- 실측: 95개 파일 스캔 **1.2초**, timer 5분 주기, 새 파일 1건 추가 시 바인드 마운트 + 스캔 브로드캐스트 → 업로드 완료까지 약 13초.
- 설정은 `/etc/gshare-sync.conf`(JSON) — 키와 기본값은 arm64 문서 13장 표와 같고, 뷰어 Sync 탭에서도 편집할 수 있습니다.

---

## 9. waydroid-viewer

```bash
mkdir -p /opt/redroid-viewer
cp viewer/app.py viewer/index.html /opt/redroid-viewer/
install -m644 systemd/waydroid-viewer.service /etc/systemd/system/waydroid-viewer.service
# BIND_ADDRS 에 접속 IP 추가 (127.0.0.1,<CT_IP>), PORT 기본 8088
nano /etc/systemd/system/waydroid-viewer.service
systemctl daemon-reload
systemctl enable --now waydroid-viewer.service
curl -sS http://127.0.0.1:8088/api/ping
```

- `VIDEO_STREAM=0` + `AUTO_SLEEP_SECONDS=120` (arm64와 같은 유닛).
- 기본 화면은 **Sync** 탭이며 gshare-sync·Google 포토 상태 조회, `/etc/gshare-sync.conf` 편집, 타이머 제어, 포토 재기동(WAL 정리)을 화면을 깨우지 않고 처리합니다. 화면은 `화면` 탭 또는 `?view=screen`으로 열면 됩니다. API는 arm64 문서 14장과 같습니다.
- 원격 접속은 Tailscale Serve(`tailscale serve --bg --https=8446 http://127.0.0.1:8088`)나 LAN 바인드로.
- `H.264` 스트림은 이 환경에서도 `MediaCodec 0x80001001`로 실패하므로 끄는 것을 권장합니다.
  (`CodecException` 680건 → 0건, PVE 온도 82 → 67~72 °C, load 5.85 → 1.19)

---

## 10. 로그인 → 백업 ON → 타이머 활성화

1. 뷰어에서 Google 포토 로그인.
2. `프로필 → 백업` 토글 ON → **"Backup is on"** + **"This Pixel can back up unlimited photos & videos at no charge."** 문구 확인.
   문구는 백업이 켜진 상태에서만 나타납니다(토글 OFF 화면에는 없음).
3. `Backup options`에서 Default Backup(카메라 롤 전체) ON 확인 — `DCIM/gshare`가 카메라 롤로 잡힙니다.
4. `systemctl enable --now gshare-sync.timer`
5. NAS에 새 사진을 넣고 Google 포토에서 **"Backed up / Original quality / This item doesn't take up space in your account storage."** 와
   계정 용량 불변(예: 262.08 MB of 15 GB 그대로)을 확인합니다.
6. 필요하면 Play 스토어를 끄고(`pm disable-user --user 0 com.android.vending`), Google 포토 `gphotos0.db-wal`이 크게 쌓이면 뷰어 Sync 탭에서 **포토 재기동**으로 정리합니다.

---

## 11. amd64 실측 — CPU·발열·RAM

측정 조건: CPU는 CT111 `/proc/<pid>/stat` 5초 델타(100 % = 1코어; 당시 2코어 = 최대 200 %), 온도는 PVE `sensors`, load는 PVE `/proc/loadavg`.
(야간 측정 당시 2코어 / 3072 MB + swap 512 MB, 이후 3코어 / 4096 MB + swap 1024 MB로 증설)

| 시점 | 조건 | PVE 온도 | load 1m | CT RAM | 주요 프로세스 CPU |
|---|---|---|---|---|---|
| 변경 전 참고 | 화면 ON + H.264 재시작 루프 | 80.0 °C | 7.53 | — | surfaceflinger 34.7 %, photos 40.3 %, omx 13.6 % |
| 15:39 | 변경 전: 화면 ON + 루프 | 78.0 °C | 3.54 | 3022.8 MB | photos 61.3 %, media.module 24.2 %, system_server 21.7 % |
| 15:56 | 루프 중지, 화면 ON (Photos 검색 인덱싱) | 83.0 °C | 7.54 | 2832.0 MB | photos 197.6 %, mediaextractor 20.2 % |
| 16:11 | 루프 중지, **화면 OFF 수면** (인덱싱 계속) | 82.0 °C | 6.39 | 3039.8 MB | photos 177.3 % |
| 16:22 | Android 재부팅 후, 루프 없음, 화면 ON(런처) | 82.0 °C | 5.85 | 3035.9 MB | photos 40.7 % |
| 16:23 | 재부팅 후 화면 OFF 12초 | **67.0 °C** | 3.07 | 2979.0 MB | 전부 < 0.3 % |
| 16:24 | 재부팅 후 화면 OFF 2분 | **72.0 °C** | **1.19** | 2990.7 MB | system_server 0.6 % |

- 초기 대량 동기화(약 957 MB, `.mp4` 다수)에서 photos CPU가 **181 % 안팎**까지 오릅니다 — 소프트웨어 `MediaCodec` + GC 때문이며
  멈춤/네트워크 버그가 아닙니다. 인덱싱이 끝나고 화면이 꺼지면 내려갑니다.
- **N100 vs Cortex-A72**: 소프트웨어 렌더링은 N100이 절대 성능이 높아 인덱싱을 빠르게 끝내지만, 그만큼 순간 CPU·온도가 크게 튑니다
  (Photos 로컬 검색 인덱싱이 1~2코어를 20분 가까이, 수면 중에도 잡음). RPi4는 절대 성능이 낮은 대신 상시 부하가 낮고 온도가 안정적입니다(32–36.5 °C).
- 절전(Asleep) 상태: PVE 68–72 °C, load 1.19, Android 프로세스 CPU 사실상 0 %.
- 자동 절전 실측: 120초 아이들 → `auto-sleep: keyevent 223 (idle 121s) -> Asleep`, `/mjpeg` 접속 → `auto-wake: keyevent 224 (mjpeg) -> Awake`.
  상태 조회(`/api/status`·`/api/ping`·`/api/rpc/status|ui|screenshot`)는 깨우지 않음.

---

## 12. OOM 주의 — `/tmp`는 tmpfs

- CT111의 `/tmp`는 tmpfs(7.7 GB)이고 그 사용량이 cgroup 메모리 한도(당시 3072 MB)에 합산됩니다.
  `gphotos0.db`(860 MB) 같은 큰 파일을 `/tmp`에 복사하다가 OOM으로 컨테이너가 멈춘 적이 있습니다(당시 `pct start 111`로 복구).
- Android는 lxcfs가 없으면 호스트 메모리(15.7 GB)를 자기 메모리로 인식합니다(`MemTotal 15,701 MB`). 한도는 cgroup이 겁니다.
- DB 조회는 복사하지 말고 읽기 전용으로 직접 여세요:

```bash
sqlite3 "file:/root/.local/share/waydroid/data/data/com.google.android.apps.photos/databases/gphotos0.db?mode=ro" "select count(*) from local_media;"
```

- `pct exec 111 -- cat /sys/fs/cgroup/memory.current`가 한도(예: 4294967296)에 붙지 않게 주의합니다.

---

## 13. 상태 확인·롤백

```bash
pct exec 111 -- bash -c '
  systemctl is-active waydroid-container waydroid-session waydroid-viewer
  systemctl list-timers gshare-sync.timer
  waydroid status
  curl -sS http://127.0.0.1:8088/api/status | head -c 300
  echo; mount | grep -c "DCIM/gshare"
'
```

| 항목 | 되돌리기 |
|---|---|
| 뷰어 H.264 끄기 | 유닛 `Environment=VIDEO_STREAM=0` 추가 후 `systemctl daemon-reload && systemctl restart waydroid-viewer` (코드 기본값은 1) |
| Magisk/모듈 | `wsu remove -y` 후 `systemctl restart waydroid-session` |
| 백업 ON 되돌리기 | Google 포토 앱에서 백업 토글 OFF |
| 타이머 | `systemctl disable --now gshare-sync.timer` |
| CT 중지 | `pct stop 111` (데이터·이미지 보존) |
