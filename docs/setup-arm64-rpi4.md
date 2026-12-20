# arm64 (Raspberry Pi 4) 구축 가이드

Raspberry Pi 4 (4 GB 모델, Cortex-A72 4코어, RAM 3.7 GiB, SSD 117 GB) + **Debian 13 (trixie)** + 커널 `6.18.65+rpt-rpi-v8` (aarch64)에서
Waydroid 1.6.3 (LineageOS 20, Android 13, GAPPS) + KitsuneMagisk Next(Zygisk) + GPhotosUnlimited v5 + waydroid-viewer + gshare-sync를
구축한 순서입니다. 이 문서의 값은 2026-12-20 실측 기준입니다.

> 표시: `<NAS_IP>` = NAS IP, `<NAS_EXPORT_PATH>` = NAS 사진 공유 export 경로(예: `/volume1/photo/Photos`), `<LAN_IP>` = 이 호스트의 LAN IP.
> 이 문서에는 개인 IP·계정·경로가 들어 있지 않으니 자기 환경 값으로 바꿔 쓰세요.

---

## 0. 준비물

- Raspberry Pi 4 (2 GB 이상이면 가능하지만 4 GB 권장), 64-bit Debian 13 (trixie), 부팅 SSD(또는 USB) 64 GB+
  - Waydroid 이미지가 약 3.3 GB(`system.img` 2.91 GB + `vendor.img` 422 MB), 설치 후 호스트 `/` 사용량이 +5 GB 늘어납니다.
- `aarch64` 사용자 공간, root / sudo 권한
- NAS에 NFSv4 share 가능한 사진 폴더
- Google 계정(백업 받을 계정), 인터넷 연결

커널 binder는 Raspberry Pi 커널에 내장(`CONFIG_ANDROID_BINDER_IPC=y`, `CONFIG_ANDROID_BINDERFS=y`)돼 있어 별도 모듈 설치는 필요 없습니다.
Waydroid가 부팅 시 `/dev/binderfs`를 마운트하고 `/dev/binder` 심링크를 만듭니다.

---

## 1. Waydroid 설치

```bash
sudo curl -fsSL --proto '=https' --tlsv1.2 https://repo.waydro.id/waydroid.gpg -o /usr/share/keyrings/waydroid.gpg
echo "deb [signed-by=/usr/share/keyrings/waydroid.gpg] https://repo.waydro.id/ trixie main" \
  | sudo tee /etc/apt/sources.list.d/waydroid.list
sudo apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y \
  waydroid weston pipewire wireplumber pipewire-pulse xwayland adb python3-pil nfs-common
```

설치된 버전(실측): `waydroid 1.6.3`, `weston 14.0.2`, `adb 1:34.0.5-12`, `python3-pil 11.1.0`, `nfs-common 1:2.8.3-1`.
(`python3-gbinder`은 waydroid 의존성으로 함께 설치됩니다.)

---

## 2. 필수 패치 ① — 커널 cmdline에 `psi=1`

**증상**: 컨테이너가 약 20초 뒤 `STOPPED`로 돌아가고 `waydroid.log`에
`critical process 'lmkd' exited 4 times before boot completed` / `InitFatalReboot`가 반복됩니다.

**원인**: RPi 커널은 `CONFIG_PSI=y` + `CONFIG_PSI_DEFAULT_DISABLED=y`라 `/proc/pressure/`가 없습니다.
Android 13의 `lmkd`는 PSI를 읽다가 종료되고, init이 재부팅을 반복합니다.

```bash
sudo cp -a /boot/firmware/cmdline.txt /boot/firmware/cmdline.txt.bak
sudo sed -i '1s/$/ psi=1/' /boot/firmware/cmdline.txt
cat /boot/firmware/cmdline.txt      # 줄 끝에 psi=1 이 붙었는지 확인
sudo reboot
```

재부팅 후:

```bash
ls /proc/pressure/                  # cpu io memory 가 보여야 함
```

---

## 3. Waydroid 초기화 (GAPPS)

```bash
# 다운로드에 수 분 걸립니다. 터미널이 끊기지 않게 nohup 등으로 돌려도 좋습니다.
sudo waydroid init -s GAPPS -f
ls -lh /var/lib/waydroid/images/    # system.img, vendor.img
```

실측 이미지: system OTA `lineage-20.0-20260927-GAPPS-waydroid_arm64-system`, vendor MAINLINE arm64.

`/var/lib/waydroid/waydroid.cfg`에서 다음 값을 확인/설정합니다:

```ini
[waydroid]
arch = arm64
vendor_type = MAINLINE
suspend_action = none
auto_adb = False
```

```bash
sudo sed -i 's/^suspend_action = .*/suspend_action = none/' /var/lib/waydroid/waydroid.cfg
grep -nE 'arch|vendor_type|suspend_action|auto_adb' /var/lib/waydroid/waydroid.cfg
```

> `suspend_action = none`은 5장의 패치를 적용해야 실제로 "아무 것도 하지 않음"이 됩니다.

---

## 4. 헤드리스 세션 준비 (weston + pipewire + dbus)

Waydroid는 화면(세션)이 있어야 앱이 돌아갑니다. 디스플레이 없는 호스트이므로 headless weston(720×1280) 위에서 세션을 띄우는 스크립트와 systemd 유닛을 설치합니다.

```bash
sudo install -m755 scripts/start-session.sh /root/start-session.sh
sudo install -m644 systemd/waydroid-loop-devices.service /etc/systemd/system/
sudo install -m644 systemd/waydroid-session.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now waydroid-loop-devices.service waydroid-session.service waydroid-container.service
```

- `waydroid-loop-devices.service`: `/dev/loop0..7` 노드가 없으면 만들어 줍니다(패키지 기본 유닛보다 먼저 실행).
- `waydroid-session.service`: `/root/start-session.sh` 실행 → weston(`wayland-1`) + pipewire/wireplumber/pipewire-pulse + `waydroid session start`.
- `waydroid-container.service`: 패키지 기본 유닛(`waydroid container start`).

확인:

```bash
systemctl is-active waydroid-container waydroid-session
sudo waydroid status
```

---

## 5. 필수 패치 ② — nftables 네트워크 (`waydroid-net.sh` + NAT 보정)

**증상**: 컨테이너에서 DNS는 되는데 바깥으로 나가는 패킷이 **100 % loss**. Google 로그인 화면에
`Timed-out. Loading took too long.`이 뜹니다.

**원인**: waydroid 1.6.3의 `waydroid-net.sh`는 기본 `LXC_USE_NFT="false"`라 `iptables-legacy`를 쓰는데,
이 커널에는 레거시 `ip_tables` 모듈이 없어 실패합니다(`Module ip_tables not found`). `nftables`는 Docker 등에서 이미 쓰고 있습니다.

```bash
sudo bash scripts/patches/apply-waydroid-net-nft-patch.sh
# /usr/lib/waydroid/data/scripts/waydroid-net.sh 의 LXC_USE_NFT="false" -> "true"
```

`lxc-net`이 만드는 nftables 체인(`ip lxc postrouting`, `inet lxc input/forward`)에 `waydroid0`(`192.168.240.0/24`) 규칙을
멱등하게 보장하는 스크립트와 유닛을 설치합니다.

```bash
sudo install -m755 scripts/waydroid-nat-fix.sh /usr/local/bin/waydroid-nat-fix.sh
sudo install -m644 systemd/waydroid-nat-fix.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now waydroid-nat-fix.service
```

`waydroid-nat-fix.sh`가 하는 일:

- `ip lxc postrouting`: `ip saddr 192.168.240.0/24 ip daddr != 192.168.240.0/24 masquerade`
- `inet lxc input`: `iifname "waydroid0"` UDP/TCP 53, 67 허용
- `inet lxc forward`: `iifname/oifname "waydroid0"` 허용

확인(컨테이너 안에서):

```bash
sudo waydroid shell -- ping -c 3 8.8.8.8
sudo waydroid shell -- ping -c 3 accounts.google.com
# 0% packet loss 확인
```

재부팅 후에도 규칙이 유지되도록 `waydroid-nat-fix.service`가 부팅 시 다시 실행됩니다.

---

## 6. 필수 패치 ③ — `suspend_action=none`이 실제로 freeze 하지 않게

**증상**: Android가 suspend를 요청하면(화면 꺼짐 등) 컨테이너가 `lxc-freeze`로 얼어 adb가 멈추고, 뷰어의 `input keyevent 224` 깨우기도 닿지 않습니다.

**원인**: Waydroid 1.6.3 `hardware_manager.py`는 `suspend_action == "stop"`만 특별 처리하고, 그 외 값(`none` 포함)은 모두
`container_manager.freeze()`를 호출합니다.

```bash
sudo bash scripts/patches/apply-waydroid-suspend-patch.sh
# /usr/lib/waydroid/tools/services/hardware_manager.py
#   stop   -> session stop
#   freeze -> lxc-freeze
#   none   -> 아무 것도 하지 않음
```

패치는 `<파일>.orig` 백업을 남기고 멱등입니다. unified diff는 `scripts/patches/waydroid-suspend-none.diff`에 있습니다.
적용 후:

```bash
sudo systemctl restart waydroid-container.service waydroid-session.service
grep -n suspend_action /var/lib/waydroid/waydroid.cfg   # suspend_action = none
```

이제 화면이 꺼져(Asleep) 있어도 컨테이너는 `RUNNING`, adb 응답·백업 업로드가 정상입니다.

---

## 7. adb 연결 (root 키 자동 인증)

Waydroid 컨테이너는 `waydroid0`(`192.168.240.0/24`)에서 DHCP를 받습니다(실측 `192.168.240.112`).
`waydroid status` 또는 `sudo waydroid shell -- ip addr show eth0`로 주소를 확인하세요.

호스트 root의 adb 공개키를 컨테이너의 `/data/misc/adb/adb_keys`에 넣어 두면 `adb connect`가 자동 인증됩니다.

```bash
sudo adb start-server                 # /root/.android/adbkey, adbkey.pub 생성
sudo mkdir -p /root/.local/share/waydroid/data/misc/adb
sudo cp -f /root/.android/adbkey.pub /root/.local/share/waydroid/data/misc/adb/adb_keys
sudo chown 1000:2000 /root/.local/share/waydroid/data/misc/adb/adb_keys
sudo chmod 640 /root/.local/share/waydroid/data/misc/adb/adb_keys

sudo adb connect 192.168.240.112:5555
sudo adb devices                      # 192.168.240.112:5555  device
```

Android 설정값(재부팅 후에도 유지되는 값):

```bash
S=192.168.240.112:5555
sudo adb -s $S shell settings put system screen_off_timeout 60000
sudo adb -s $S shell settings put global stay_on_while_plugged_in 0
sudo adb -s $S shell settings get system screen_off_timeout   # 60000
```

> 참고: 이 Waydroid 이미지에서는 `screen_off_timeout`이 와도 PowerManager가 실제 슬립으로 전환하지 않습니다(11장의 뷰어 `AUTO_SLEEP_SECONDS`가 `keyevent 223`/`26`으로 처리).

---

## 8. Magisk — wsu + KitsuneMagisk Next + Zygisk

### 8.1 wsu 2.0.0 (aarch64)

```bash
cd /var/tmp
curl -fsSL -O https://github.com/AmanCode22/waydroidsu/releases/download/v2.0.0/wsu-2.0.0-aarch64-linux.tar.gz
tar xzf wsu-2.0.0-aarch64-linux.tar.gz
sudo install -m755 wsu-2.0.0/wsu /usr/local/bin/wsu
wsu --version
```

### 8.2 KitsuneMagisk Next `0.1.0-dev-kitsune.5869bd7f`

```bash
cd /var/tmp
curl -fsSL -o KitsuneMagisk-31024-app-release.apk \
  https://github.com/Jordan231111/KitsuneMagisk/releases/download/kitsune-canary-5869bd7f9612e1f07e7ec07420afb8f11b868cf6/app-release.apk
sudo wsu install -y --apk /var/tmp/KitsuneMagisk-31024-app-release.apk --abi arm64-v8a
sudo wsu setup -y
sudo wsu zygisk enable
sudo wsu restart
```

`wsu install`은 KitsuneMagisk 페이로드를 `/var/lib/waydroid/overlay/system/etc/init/magisk/`에 넣고 `bootanim.rc`에 부트 블록을 추가합니다.
`wsu setup`은 Magisk 매니저 앱(`io.github.jordan231111.magisk`)을 설치하고 root를 미리 허용합니다.

확인:

```bash
sudo wsu su -- magisk --zygisk-status
# {"model":"single-provider","module_api":5,"boot_ready":true,"builtin_configured":true,
#  "builtin_enabled":true,"injection_requested":true, ...}
```

> `wsu status`의 `zygisk: disabled` 줄은 wsu 표시 버그입니다. 위 `magisk --zygisk-status` JSON과
> zygote64의 `/proc/<pid>/maps`의 `libzygisk.so` 매핑으로 확인하세요.

---

## 9. GPhotosUnlimited v5 (arm64)

**arm64는 v5**를 씁니다(`zygisk/arm64-v8a.so` 포함). (amd64는 v4를 써야 합니다 — `setup-amd64-proxmox-lxc.md` 참고)

```bash
cd /var/tmp
curl -fsSL -o GPhotosUnlimited-v5.zip \
  https://github.com/Rev4N1/GPhotosUnlimited/releases/download/v5/GPhotosUnlimited-v5.zip
sudo wsu module install -y /var/tmp/GPhotosUnlimited-v5.zip
sudo wsu restart          # 또는 systemctl restart waydroid-session
sudo wsu module list      # 1 installed, 1 active  (unlimitedphotos v5)
```

모듈 기본 `fgp.prop` 값(요약):

```ini
MANUFACTURER=Google
MODEL=Pixel
FINGERPRINT=google/sailfish/sailfish:9/PPR1.180610.009/4898911:user/release-keys
BRAND=google
PRODUCT=sailfish
DEVICE=sailfish
HARDWARE=marlin
RELEASE=9
SDK=28
SECURITY_PATCH=2018-08-05
com.google.android.apps.photos.NEXUS_PRELOAD=true
com.google.android.apps.photos.PIXEL_PRELOAD=true
com.google.android.apps.photos.PIXEL_2016_PRELOAD=true
spoofBuild=1
spoofFeatures=1
verboseLogs=0
```

스푸핑 검증(선택): 기본 `verboseLogs=0`이라 `FGP/Native`·`FGP/Java` 로그가 조용합니다.
디버깅할 때는 `/data/adb/modules/unlimitedphotos/fgp.prop`(또는 `custom.fgp.prop`)의 `verboseLogs=1`로 바꾸고 재부팅한 뒤:

```bash
sudo adb -s 192.168.240.112:5555 logcat -d -s FGP/Native FGP/Java | head -40
# FGP/Java: [MODEL]: ... -> Pixel
# [BRAND]: waydroid -> google, [DEVICE]: ... -> sailfish
# [RELEASE]: 13 -> 9, [SDK]: 33 -> 28
# [com.google.android.apps.photos.NEXUS_PRELOAD]: false -> true (fgp.prop)
```

확인 후 `verboseLogs=0`으로 되돌리는 것을 권장합니다.

---

## 10. Google Photos 설치

arm64 GAPPS 이미지에는 Google 포토가 기본 설치돼 있지 않습니다. 두 가지 방법이 있습니다.

### 방법 A — Play 스토어 (가장 간단)

Play 스토어(`com.android.vending`)는 활성 상태이므로 로그인 후 Play 스토어에서 Google 포토를 설치할 수 있습니다.
(로그인·백업 ON 확인 전까지 Play 스토어는 비활성화하지 마세요.)

### 방법 B — APK 직접 설치 + 서명 검증

APKPure 같은 미러의 universal APK를 받아 설치하되, **서명이 Google 정품과 같은지 확인**하세요.
실측: `8.4.0.1038368332` (225,241,017 B, arm64-v8a 등 전 ABI 포함) — APK v2 서명 인증서 DER SHA-256
`3d7a1223019aa39d9ea0e3436ab7c0896bfb4fb679f4de5fe7c23f326c8f994a` (`O=Google, Inc`), Play 스토어 설치본과 동일.

```bash
cd /var/tmp
curl -fsSL -A "Mozilla/5.0 (X11; Linux x86_64) Chrome/120 Safari/537.36" \
  -o googlephotos.apk "https://d.apkpure.com/b/APK/com.google.android.apps.photos?version=latest"

# 서명 확인 (apksigner: Android SDK build-tools / Debian 패키지 apksigner)
apksigner verify --print-certs googlephotos.apk | grep -i SHA-256
# 또는 openssl로 META-INF/*.RSA 인증서를 꺼내 sha256 지문 확인
#   sha256(인증서 DER) == 3d7a1223019aa39d9ea0e3436ab7c0896bfb4fb679f4de5fe7c23f326c8f994a 인지 대조

sudo adb -s 192.168.240.112:5555 install -r /var/tmp/googlephotos.apk
```

설치 후 처음 실행하면 사진 접근 권한을 "Allow"하고, **"Keep your memories safe → Sign in"** 화면에서 멈춥니다(로그인 전).

---

## 11. 불필요 앱 비활성화 (선택)

```bash
sudo bash scripts/debloat-apps.sh --dry-run   # 설치된 것 중 뭘 끌지 미리 보기
sudo bash scripts/debloat-apps.sh             # pm disable-user --user 0 (되돌리기 가능)
```

Google 포토, GMS, GSF, Magisk 매니저, SystemUI, 런처, Settings, WebView, MediaProvider는 건드리지 않으며,
실행 후 "must stay enabled"로 확인합니다. Play 스토어는 로그인·백업 ON 확인 후에 `--with-play-store`(또는 `sudo waydroid shell -- pm disable-user --user 0 com.android.vending`)로 끄면 상시 대기 메모리를 줄일 수 있습니다.
`--restore`로 되돌릴 수 있습니다.

---

## 12. NAS NFS 마운트 (읽기 전용)

```bash
sudo mkdir -p /mnt/nas-gshare
sudo mount -t nfs4 -o ro,vers=4.0,rsize=524288,wsize=524288,hard,proto=tcp,timeo=600,retrans=2,sec=sys \
  <NAS_IP>:<NAS_EXPORT_PATH> /mnt/nas-gshare
findmnt /mnt/nas-gshare
```

`/etc/fstab`에 추가(백업 후):

```fstab
<NAS_IP>:<NAS_EXPORT_PATH>  /mnt/nas-gshare  nfs4  ro,vers=4.0,rsize=524288,wsize=524288,hard,proto=tcp,timeo=600,retrans=2,sec=sys,_netdev,nofail  0 0
```

재부팅 후 자동 마운트됩니다(`nofail`이라 NAS가 꺼져 있어도 부팅은 계속).

---

## 13. gshare-sync 설치 (타이머는 아직 켜지 않음)

```bash
sudo install -m755 scripts/gshare-sync.py /usr/local/bin/gshare-sync.py
sudo mkdir -p /var/lib/gshare-sync
sudo mkdir -p /root/.local/share/waydroid/data/media/0/DCIM/gshare
sudo chown 1000:1023 /root/.local/share/waydroid/data/media/0/DCIM/gshare || true
sudo chmod 755 /root/.local/share/waydroid/data/media/0/DCIM/gshare

# 선택: 설정 파일 (없어도 기본값으로 동작)
sudo install -m644 config/gshare-sync.conf.example /etc/gshare-sync.conf

sudo install -m644 systemd/gshare-sync.service systemd/gshare-sync.timer /etc/systemd/system/
sudo systemctl daemon-reload
# 지금은 켜지 말 것!
```

`/etc/gshare-sync.conf` (JSON, 선택 — 파일이 없거나 잘못된 값은 기본값으로 폴백; 뷰어 Sync 탭에서도 편집):

| 키 | 기본값 | 의미 |
|---|---|---|
| `interval_min` | `5` | 타이머 주기(분). 뷰어가 `gshare-sync.timer` override로 반영 (`5/15/30/60`) |
| `max_age_days` | `3` | 최근 N일 내 수정된 파일만 (1~90). 디렉터리 mtime은 N+1일 기준으로 가지치기 |
| `include_video` | `true` | 동영상 확장자 포함 여부 |
| `exclude_exts` | `[]` | 제외할 확장자 목록 (예: `[".mp4", ".mov"]`) |
| `src_root` | `/mnt/nas-gshare` | NAS 사진 트리(NFS ro 마운트 지점, 마운트된 절대 경로) |
| `max_depth` | `6` | 루트 아래 디렉터리 깊이 제한 (1~12) |

고정 경로: `DCIM/gshare` 호스트 경로 `/root/.local/share/waydroid/data/media/0/DCIM/gshare`, 상태 파일 `/var/lib/gshare-sync/state.json`, adb `192.168.240.112:5555` (`GSHARE_SYNC_CONF` 환경변수로 설정 파일 경로만 변경 가능).
드라이런: `sudo python3 /usr/local/bin/gshare-sync.py --dry-run`

> **주의**: 백업 ON 전에 타이머를 켜면 `DCIM/gshare`에 파일이 먼저 잡혀 초기 backlog(`content_hash=NULL`)가 생길 수 있습니다.
> 15장의 순서대로 로그인 → 백업 ON 확인 후에 켜세요.

---

## 14. waydroid-viewer 설치

```bash
sudo mkdir -p /opt/redroid-viewer
sudo cp viewer/app.py viewer/index.html /opt/redroid-viewer/
# 선택: H.264(scrcpy) 서버와 uiautomator2 APK (이 구성은 VIDEO_STREAM=0이라 없어도 동작)
#   scrcpy-server-v5.1 -> /opt/redroid-viewer/scrcpy-server-v5.1   (Genymobile/scrcpy v5.1 release)
#   u2.apk             -> /opt/redroid-viewer/u2.apk               (openatx/uiautomator2)

sudo install -m644 systemd/waydroid-viewer.service /etc/systemd/system/waydroid-viewer.service
# 유닛의 BIND_ADDRS 에 접속할 IP를 추가 (예: BIND_ADDRS=127.0.0.1,<LAN_IP>)
sudo nano /etc/systemd/system/waydroid-viewer.service
sudo systemctl daemon-reload
sudo systemctl enable --now waydroid-viewer.service
```

확인:

```bash
systemctl is-active waydroid-viewer
curl -sS http://127.0.0.1:8088/api/ping
curl -sS http://127.0.0.1:8088/api/status | head -c 400
```

- 기본 `VIDEO_STREAM=0`: H.264(scrcpy) 세션을 띄우지 않고 **MJPEG(adb screencap 반복)** 로 화면을 보냅니다.
  Waydroid 이미지에서 `scrcpy-server`의 H.264 인코더가 `MediaCodec 0x80001001`로 실패하기 때문입니다.
- `AUTO_SLEEP_SECONDS=120`: 마지막 뷰어 스트림·입력 후 120초가 지나면 `keyevent 223`으로 화면을 재웁니다.
  뷰어 페이지/`/mjpeg`/RPC 입력이 오면 `keyevent 224`로 깨웁니다. 상태 조회(`/api/status`, `/api/ping`, `/api/rpc/screenshot` 등)는 깨우지 않습니다.
- 브라우저에서 `http://<LAN_IP>:8088/`을 엽니다. Tailscale을 쓴다면 `tailscale serve --bg --https=8446 http://127.0.0.1:8088` 후
  유닛의 `HTTPS_URL`을 `https://<TAILSCALE_HOST>/`로 넣으면 페이지 안내에 표시됩니다.
- **Sync 탭(기본)**: 기본 주소로 열면 Sync 탭이 열립니다. gshare-sync 타이머 상태/다음 실행/최근 실행/journal 마지막 40줄·마운트 목록, Google 포토 프로세스·`gphotos0.db`/WAL 크기·온도·loadavg·RAM·컨테이너 `eth0`, `/etc/gshare-sync.conf` 편집, 타이머 ON/OFF·지금 실행·포토 재기동을 모바일 카드 UI로 제공합니다. 조회·제어 모두 화면을 깨우지 않습니다(`mWakefulness`는 `dumpsys power`로만 읽음).
- **화면 탭**: 화면은 `화면` 탭을 누르거나 `?view=screen`(`?tab=screen`·`#screen`도 인식)으로 엽니다. 서버의 `GET /`는 `?view=screen`·`?tab=screen`일 때만 자동 깨우기(`POWER.note_activity`)를 호출하고, 기본 `GET /`는 깨우지 않습니다.
- API: `GET /api/sync/status`, `GET /api/sync/photos`, `POST /api/sync/config`, `POST /api/sync/toggle` (`{"enabled": true|false}`), `POST /api/sync/run`, `POST /api/sync/photos/restart`.
- 텍스트 입력: 영문·숫자는 `VIDEO_STREAM=0`에서도 `adb shell input text` 폴백으로 전송됩니다. 한글은 scrcpy 제어 채널(클립보드+PASTE)이 있어야 하므로 `VIDEO_STREAM=0`에서는 전송되지 않습니다.

---

## 15. 로그인 → 백업 ON → 동기화 활성화

1. 뷰어를 열어 Google 포토에 로그인합니다.
2. `프로필 → 백업 → 백업 설정`으로 들어가 **백업 토글 ON**.
   - **"Backup is on"** 과 **"This Pixel can back up unlimited photos & videos at no charge."** 문구가 보여야 합니다.
   - 문구는 백업이 켜진 상태에서만 노출됩니다. 안 보이면 앱을 강제 종료·재실행하거나 재부팅한 뒤 다시 확인하세요.
3. 백업 옵션에서 **Default Backup**(카메라 롤 전체)이 ON인지 확인합니다.
   `DCIM/gshare`는 MediaStore에서 카메라 롤(images/video)로 잡힙니다.
4. 이제 타이머를 켭니다:

```bash
sudo systemctl enable --now gshare-sync.timer
systemctl list-timers gshare-sync.timer
sudo journalctl -u gshare-sync.service -n 30 --no-pager
```

5. 검증: NAS 사진 폴더에 새 이미지를 하나 넣고(또는 다음에 폰이 올리면), 몇 분 안에
   Google 포토에서 그 사진을 열어 **"Backed up / Original quality / This item doesn't take up space in your account storage."**
   문구와 계정 용량 변화 없음을 확인합니다.
   - 실측: 스캔 브로드캐스트 후 업로드 완료까지 약 13초, NAS 추가 → 완료까지는 타이머 주기(5분) 포함 약 2분 20초.
   - 화면이 꺼진(Asleep) 상태에서도 동일하게 업로드됩니다.
6. Play 스토어 비활성화(선택): 백업이 정상 동작하는 것을 확인한 뒤
   `sudo waydroid shell -- pm disable-user --user 0 com.android.vending`(또는 `scripts/debloat-apps.sh --with-play-store`).
7. WAL 정리 팁: 뷰어 Sync 탭의 `WAL` 값이 크게 쌓이면(예: 수백 MB~GB) **포토 재기동**을 누르세요.
   Google 포토를 강제 종료·재실행해 `gphotos0.db-wal`을 정리합니다(실측 1.8 GB → 17 KB, 백업 설정·스푸핑 유지).

---

## 16. 상태·롤백 요약

```bash
# 상태
systemctl is-active waydroid-container waydroid-session waydroid-viewer waydroid-nat-fix
systemctl list-timers gshare-sync.timer
sudo waydroid status
sudo adb -s 192.168.240.112:5555 shell getprop sys.boot_completed   # 1
findmnt /mnt/nas-gshare
curl -sS http://127.0.0.1:8088/api/status
curl -sS http://127.0.0.1:8088/api/sync/status | head -c 500   # Sync 탭 조회(화면 안 깨움)
curl -sS http://127.0.0.1:8088/api/sync/photos | head -c 500
```

롤백:

| 항목 | 되돌리기 |
|---|---|
| `psi=1` | `sudo cp /boot/firmware/cmdline.txt.bak /boot/firmware/cmdline.txt` 후 재부팅 (`psi=1` 제거 시 Android 부팅 불가 원상복귀) |
| net nft 패치 | `sudo cp /usr/lib/waydroid/data/scripts/waydroid-net.sh.orig /usr/lib/waydroid/data/scripts/waydroid-net.sh` |
| suspend 패치 | `sudo cp /usr/lib/waydroid/tools/services/hardware_manager.py.orig <같은 경로>` 후 세션 재시작 |
| nat-fix | `sudo systemctl disable --now waydroid-nat-fix.service` |
| Magisk | `sudo wsu remove -y` |
| gshare-sync | `sudo systemctl disable --now gshare-sync.timer` |
| NFS | `/etc/fstab`에서 해당 줄 삭제 후 `sudo umount /mnt/nas-gshare` |
| 뷰어 | `sudo systemctl disable --now waydroid-viewer.service` |

---

## 17. 실측 참고값 (RPi4)

| 시점 | CPU(10초) | RAM (free -m) | 온도 | `/` 사용량 |
|---|---|---|---|---|
| 작업 전 | load 0.x | 429 used / 3364 avail | 32.1 °C | 18G / 117G (16 %) |
| 화면 ON·정지 (Photos 로그인 화면) | 5.8 % | 1655 used / 2139 avail | 35.0 °C | 23G / 117G (20 %) |
| 화면 Asleep (뷰어 자동 절전) | 4.6 % | 1668 used / 2126 avail | 34.0 °C | 23G / 117G (20 %) |
| 재부팅 후 안정 | 2.9 % | 1645 used / 2149 avail | 34.0 °C | 23G / 117G (20 %) |
| 재부팅 직후 (GMS 초기화) | 7.2 % | 1579 used / 2215 avail | 36.5 °C | 23G / 117G (20 %) |

- `surfaceflinger` CPU: 입력 중 4.90 %, 정적 화면 0.0 %, Asleep 0.0 %, 깨우기 순간 +0.39 s.
- 호스트 재부팅 2회 후에도 위 구성(psi, nft NAT, suspend 패치, Magisk/모듈, 뷰어, 세션)이 자동 복구되는 것을 확인했습니다.
