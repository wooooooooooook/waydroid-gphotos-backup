# waydroid-gphotos-backup

![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)
![Waydroid](https://img.shields.io/badge/Waydroid-1.6.3%20%C2%B7%20LineageOS%2020%20%C2%B7%20Android%2013-blue)
![arch](https://img.shields.io/badge/arch-arm64%20(RPi4)%20%7C%20amd64%20(Proxmox%20LXC)-lightgrey)

NAS에 모이는 사진·영상을 **Waydroid(Android 13)** 안의 Google 포토 앱으로 자동 업로드하는 자가 호스팅 구성입니다.
`KitsuneMagisk Next`(Zygisk) + `Rev4N1/GPhotosUnlimited` 모듈로 Google 포토가 보는 기기 값을 Pixel(sailfish, Android 9)로 바꿔
**"This Pixel can back up unlimited photos & videos at no charge"** (원본 화질 · 계정 용량 0) 상태로 백업합니다.

> **English** — Self-hosted Waydroid (LineageOS 20 / Android 13, GAPPS) running Google Photos with KitsuneMagisk Next (Zygisk) and the GPhotosUnlimited module (Pixel/sailfish spoof → unlimited original-quality backup). A small host script (`gshare-sync.py`) bind-mounts recent files from a read-only NFS photo share into `DCIM/gshare` and sends MediaStore scan broadcasts; a tiny web viewer (`viewer/`) exposes the Waydroid screen over MJPEG with adb-based input/RPC, plus a **Sync** tab (`/api/sync/*`, the default view) that shows gshare-sync / Google Photos status, edits `/etc/gshare-sync.conf`, toggles the timer and restarts Photos without waking the screen (`?view=screen` opens the screen view directly). Documented and measured on **arm64 (Raspberry Pi 4)** and **amd64 (Proxmox VE LXC)**.

---

## 어떻게 동작하나

```
  NAS (NFSv4, ro)                        Host  (RPi4 arm64  |  Proxmox LXC amd64)
 ┌──────────────────┐                  ┌──────────────────────────────────────────────────────┐
 │ Photos/…         │   /mnt/nas-gshare │ /usr/local/bin/gshare-sync.py   (systemd timer, 5m) │
 │  2026/12/*.jpg   │◄─────────────────│  ① mtime 최근 N일 스캔 (디렉터리 mtime으로 가지치기)  │
 │  *.mp4 …         │   (ro bind)      │  ② 파일마다 bind mount → …/android/data/media/0/DCIM/gshare │
 └──────────────────┘                  │  ③ 파일마다 adb broadcast MEDIA_SCANNER_SCAN_FILE      │
                                       │                    │                                 │
                                       │     ┌──────────────▼─────────────────────────────┐   │
                                       │     │ Waydroid 1.6.3 (LineageOS 20, Android 13)   │   │
                                       │     │  · Google Photos + GMS + GSF               │   │
                                       │     │  · KitsuneMagisk Next (wsu, Zygisk)         │   │
                                       │     │  · GPhotosUnlimited  v5 (arm64) / v4 (x86_64)│  │
                                       │     │      → Pixel/sailfish 지문 · NEXUS_PRELOAD   │  │
                                       │     └──────────────┬─────────────────────────────┘   │
                                       └────────────────────┼─────────────────────────────────┘
                                                            │ HTTPS 업로드 (원본 화질, 용량 0)
                                                            ▼
                                                   Google Photos (무제한 백업)

  브라우저 ──LAN / Tailscale──► waydroid-viewer :8088 (Sync 탭 + MJPEG + 터치/키/텍스트 RPC)
                                         │ adb
                                         └──► Waydroid (keyevent 224/223 자동 깨우기/절전)
```

1. 스마트폰이 NAS(예: 삼성 계열 폴더 백업, Quick Share 등)에 새 사진·영상을 올립니다.
2. `gshare-sync.timer`가 5분마다 `gshare-sync.py`를 실행해 **최근 N일(`/etc/gshare-sync.conf`의 `max_age_days`, 기본 3일) 안에 수정된 미디어 파일**을 찾습니다.
3. 그 파일들만 `DCIM/gshare/`로 **파일 단위 bind mount**하고(심볼릭 링크는 Android Media FUSE가 숨겨서 MediaStore에 안 잡힘) MediaStore 스캔 브로드캐스트를 보냅니다.
4. Google 포토가 새 파일을 카메라 롤로 인식하고, Pixel로 스푸핑된 앱이 **무제한(용량 0)** 으로 업로드합니다.
5. 화면이 꺼져(Asleep) 있어도 업로드는 진행됩니다(실측: 스캔 브로드캐스트 → 업로드 완료까지 약 13초).
6. 창(`max_age_days`)을 벗어난 파일은 unmount·삭제되고 다시 스캔됩니다. NAS 원본은 읽기 전용(NFS `ro`)이라 건드리지 않습니다.

### 뷰어 Sync 탭 (`/api/sync/*`)

`waydroid-viewer`의 기본 화면은 **Sync** 탭이고, 조회·설정만 하므로 **Waydroid 화면을 깨우지 않습니다**(기본 `GET /`는 깨우지 않고, `?view=screen`/`?tab=screen`으로 열거나 `화면` 탭으로 전환할 때 화면을 깨웁니다).

| 기능 | API |
|---|---|
| 타이머·최근 실행·journal 40줄·마운트 목록·현재 설정 | `GET /api/sync/status` |
| Google 포토 프로세스(PID/CPU/RSS)·`gphotos0.db`/WAL 크기·온도·loadavg·RAM·`eth0` RX/TX·`mWakefulness`(dumpsys 조회만) | `GET /api/sync/photos` |
| 설정 저장 (`/etc/gshare-sync.conf` 원자적 기록, 주기 변경 시 timer override) | `POST /api/sync/config` |
| 타이머 켜기/끄기 (`systemctl enable/disable --now gshare-sync.timer`) | `POST /api/sync/toggle` `{"enabled": true\|false}` |
| 지금 한 번 동기화 (`systemctl start gshare-sync.service`) | `POST /api/sync/run` |
| Google 포토 강제 종료 후 재실행 (WAL 정리·스푸핑 재적용) | `POST /api/sync/photos/restart` |

---

## 구성 요소

| 구성 | 무엇 | 비고 |
|---|---|---|
| **Waydroid** 1.6.3 | LineageOS 20 / Android 13 GAPPS (`waydroid init -s GAPPS -f`) | arm64는 Raspberry Pi 커널 내장 binder 사용, amd64는 호스트 `binder_linux` 모듈 + `binderfs` |
| **wsu** 2.0.0 (`AmanCode22/waydroidsu`) | Waydroid 안에 Magisk를 설치하는 SU 도구 | `wsu install --apk … --abi arm64-v8a` / `x86_64` |
| **KitsuneMagisk Next** `0.1.0-dev-kitsune.5869bd7f` (`Jordan231111/KitsuneMagisk`) | Magisk + 내장 Zygisk | `wsu setup`, `wsu zygisk enable` |
| **GPhotosUnlimited** (`Rev4N1/GPhotosUnlimited`) | Zygisk 모듈. Google 포토 프로세스에서 `Build.*`·`hasSystemFeature`를 Pixel(sailfish)로 오버라이드 | **arm64는 v5, amd64는 v4** — v5부터 `x86_64.so`가 빠졌습니다 |
| **Google Photos** 8.4.0.1038368332 | APKPure 미러 범용 APK(서명 검증 후 설치) 또는 Play 스토어 | 서명 인증서 해시는 `docs/setup-arm64-rpi4.md` 참고 |
| **`scripts/gshare-sync.py`** + systemd timer | NAS 최근 파일 → `DCIM/gshare` bind mount + MediaStore 스캔 | 기본 3일 창·5분 주기, `/etc/gshare-sync.conf`(JSON)로 조정, 상태 파일 `/var/lib/gshare-sync/state.json` |
| **`viewer/` (redroid-viewer)** | Waydroid 화면을 MJPEG로 보여 주고 터치·키·텍스트·UI 덤프·스크린샷 RPC를 제공하는 단일 파이썬 서버. **Sync** 탭이 동기화·Google 포토 상태 조회, 설정 저장(`/etc/gshare-sync.conf`), 타이머 제어, 포토 재기동 담당 | 기본 탭 **Sync**(화면 미깨움) · `?view=screen`으로 화면 탭, `VIDEO_STREAM=0`(MJPEG 전용), `AUTO_SLEEP_SECONDS=120`, 자동 깨우기/절전 포함 |
| **`scripts/debloat-apps.sh`** | 불필요한 Android 앱 `pm disable-user` 비활성화 | Google 포토/GMS/GSF/Magisk/SystemUI 등은 유지 |

---

## arm64 (Raspberry Pi 4) vs amd64 (Proxmox VE LXC) — 실측 비교

| 항목 | arm64 — Raspberry Pi 4 | amd64 — Proxmox VE LXC |
|---|---|---|
| 호스트 | Raspberry Pi 4 Model B (Cortex-A72 4코어), RAM 3.7 GiB, SSD 117 GB | Intel N100, LXC 3코어 / 4 GiB RAM + 1 GiB swap, rootfs 16 GB |
| OS / 커널 | Debian 13 (trixie), `6.18.65+rpt-rpi-v8` | Debian, 호스트 커널 + `binder_linux` 모듈 |
| binder | 커널 내장 (`CONFIG_ANDROID_BINDER_IPC=y`, `binderfs`) | 호스트 `modprobe binder_linux` + LXC `cgroup2`/`mount.entry` 로 `/dev/binderfs` 전달 |
| Waydroid 이미지 | GAPPS arm64 (`system.img` 2.91 GB + `vendor.img` 422 MB) | GAPPS x86_64 |
| GPhotosUnlimited | **v5** (`zygisk/arm64-v8a.so`) | **v4** (`zygisk/x86_64.so`) |
| CPU — 화면 절전/유휴 | 4.6 % (10초, 자동 절전), 재부팅 후 안정 2.9 % | surfaceflinger·photos 0 %, system_server ~1.6 % (2코어 시절 5초 델타) |
| CPU — 화면 ON, 정적 화면 | 5.8 % (Photos 로그인 화면 정지) | photos 40.7 % (런처), 197.6 %까지 (로컬 검색 인덱싱 중) |
| CPU — 초기 대량 동기화 | — | ~181–198 % (2코어 한도) — `.mp4` 약 957 MB 처리 시 (소프트웨어 MediaCodec + GC) |
| RAM 사용 | 1.65–1.67 GiB / 3.7 GiB (available > 2.1 GiB) | 2.98–3.04 GiB / 3.07 GiB(2코어·3 GB 시절) → **3코어·4 GB 권장** |
| 온도 | 32 → 36.5 °C (SoC) | 67–72 °C (절전) ↔ 82–83 °C (화면 ON·Photos 인덱싱, PVE 패키지 센서) |
| 저장소 | 26 GB / 117 GB (23 %), 설치 시 +5 GB | rootfs 16 GB (이미지 3.3 GB + Android 데이터) |
| H.264(scrcpy) 스트림 | 실패 → `VIDEO_STREAM=0` | 실패(`MediaCodec 0x80001001`) → `VIDEO_STREAM=0` |
| 뷰어 자동 절전/깨우기 | `keyevent 223`→Asleep, 입력 시 `224`→Awake | 동일 |

> 숫자는 각 문서의 측정 시점·조건에서 나온 값입니다. amd64는 야간 측정 당시 2코어/3 GB 구성이었고, 이후 3코어/4 GB + 1 GB swap으로 늘렸습니다.
> 두 플랫폼 모두 **하드웨어 H.264 인코더가 없어**(scrcpy `SurfaceEncoder` → `MediaCodec.configure` 실패) 라이브 H.264 대신 MJPEG(adb `screencap` 반복, 약 5 fps)로 화면을 봅니다.

---

## 저장소 구조

```
.
├── README.md
├── LICENSE                                   # MIT
├── config/
│   └── gshare-sync.conf.example              # /etc/gshare-sync.conf 예시 (interval_min, max_age_days, …)
├── docs/
│   ├── setup-arm64-rpi4.md                   # Raspberry Pi 4 (arm64) 단계별 구축
│   ├── setup-amd64-proxmox-lxc.md            # Proxmox VE LXC (amd64) 단계별 구축
│   └── troubleshooting.md                    # 실제로 부딪힌 문제와 해결
├── scripts/
│   ├── gshare-sync.py                        # NAS 최근 파일 → DCIM/gshare bind mount + 스캔
│   ├── start-session.sh                      # 헤드리스 세션 (weston + pipewire + dbus + waydroid session)
│   ├── waydroid-nat-fix.sh                   # nftables NAT/forward 보정 (멱등)
│   ├── debloat-apps.sh                       # 불필요 패키지 비활성화 (되돌리기 가능)
│   └── patches/
│       ├── apply-waydroid-suspend-patch.sh   # suspend_action=none → lxc-freeze 건너뛰게
│       ├── waydroid-suspend-none.diff        # 위 패치의 unified diff
│       └── apply-waydroid-net-nft-patch.sh   # waydroid-net.sh 를 nftables 모드로
├── viewer/
│   ├── app.py                                # redroid-viewer 서버 (MJPEG + RPC + Sync API + 자동 절전/깨우기)
│   ├── index.html                            # 뷰어 웹 UI (Sync/화면 탭, 모바일 카드 UI, fetch+ReadableStream → canvas, 재연결 watchdog)
│   └── requirements.txt                      # Pillow (MJPEG JPEG 인코딩용)
└── systemd/
    ├── gshare-sync.service
    ├── gshare-sync.timer
    ├── waydroid-nat-fix.service
    ├── waydroid-viewer.service
    ├── waydroid-session.service
    └── waydroid-loop-devices.service
```

---

## 빠른 시작

### arm64 — Raspberry Pi 4

👉 **[docs/setup-arm64-rpi4.md](docs/setup-arm64-rpi4.md)**

핵심 4가지 (이걸 빼먹으면 부팅 실패·로그인 타임아웃·절전 후 멈춤이 납니다):

1. `/boot/firmware/cmdline.txt`에 **`psi=1`** — RPi 커널은 `CONFIG_PSI_DEFAULT_DISABLED=y`라 `/proc/pressure/`가 없고, Android 13 `lmkd`가 죽어 `InitFatalReboot` 무한 재부팅.
2. `waydroid-net.sh`의 **`LXC_USE_NFT="true"`** + `waydroid-nat-fix.sh` — 레거시 `ip_tables`가 없는 커널이라 nftables로 NAT/forward를 넣어야 합니다(안 하면 DNS는 되는데 패킷 100 % loss → Google 로그인 "Timed-out").
3. **`hardware_manager.py` suspend 패치** — Waydroid 1.6.3은 `suspend_action=none`도 `lxc-freeze`로 처리해 컨테이너가 얼고 adb가 멈춥니다.
4. **KitsuneMagisk Next + Zygisk + GPhotosUnlimited v5** — arm64는 v5에 `arm64-v8a.so`가 있습니다.

### amd64 — Proxmox VE LXC

👉 **[docs/setup-amd64-proxmox-lxc.md](docs/setup-amd64-proxmox-lxc.md)**

- LXC는 `features: nesting=1`, `lxc.cgroup2.devices.allow` + `/dev/binderfs`·`/dev/loop-control`·`/dev/fuse` 마운트가 필요합니다.
- **GPhotosUnlimited는 반드시 v4** — v5부터 `x86_64` 지원이 빠졌습니다.
- 권장: 3코어 / 4 GiB RAM / 1 GiB swap (2코어·3 GB는 Photos 인덱싱 중 3 GB 한도에 붙고 `/tmp`(tmpfs)에 큰 파일을 두면 OOM).
- NAS는 LXC도 호스트에서 NFS `ro`를 직접 마운트(`mp0: /mnt/nas-gshare,mp=/mnt/nas-gshare,ro=1`)하고 컨테이너 안에서 `gshare-sync.py`가 파일 단위 bind mount 합니다.

### 공통: 로그인·백업 ON → 동기화 켜기 순서

1. 뷰어로 Google 포토에 **로그인**(계정은 원하는 계정 사용, 신뢰하는 기기에서만).
2. Google 포토 `프로필 → 백업 → 백업 설정`에서 **Backup is on** + **"This Pixel can back up unlimited photos & videos at no charge."** 문구를 먼저 확인합니다.
3. **그 다음** `sudo systemctl enable --now gshare-sync.timer` 로 NAS 동기화를 켭니다.
   - 백업을 켜기 전에 이미 `DCIM/gshare`에 있던 파일은 `content_hash=NULL`인 채 "Getting ready to back up • N items left"로 남을 수 있습니다. 새로 들어오는 파일만 정상 업로드됩니다(아래 `docs/troubleshooting.md`).
4. (선택) 로그인·백업 확인 후 `scripts/debloat-apps.sh --with-play-store` 또는 `waydroid shell -- pm disable-user --user 0 com.android.vending` 으로 Play 스토어를 비활성화합니다(상시 대기 메모리 절약).
5. (선택) Google 포토 `gphotos0.db-wal`이 크게 쌓이면(예: 수백 MB~GB) 뷰어 **Sync 탭 → 포토 재기동**으로 프로세스를 강제 종료·재실행해 WAL을 정리합니다(백업 상태는 유지).

---

## 실제로 부딪힌 함정 (요약)

| 증상 | 원인 | 해결 |
|---|---|---|
| 컨테이너가 20초쯤 뒤 `STOPPED`, `critical process 'lmkd' exited` | `/proc/pressure` 없음 (`CONFIG_PSI_DEFAULT_DISABLED`) | 커널 cmdline에 `psi=1` |
| Google 로그인 **Timed-out. Loading took too long**, ICMP 100 % loss | `waydroid-net.sh`가 레거시 `iptables-legacy`로 실패(NFT 규칙 없음) | `LXC_USE_NFT="true"` + `waydroid-nat-fix.sh` |
| 화면 끄면 adb·뷰어 입력이 멈춤, `lxc-freeze` 로그 | `suspend_action=none`도 freeze | `hardware_manager.py` 패치 |
| `CodecException 0x80001001` 반복(수백 건), CPU·온도 상승 | H.264 인코더 없음 | `VIDEO_STREAM=0` (MJPEG로 폴백) |
| 뷰어에서 영문 텍스트가 안 들어감 | `VIDEO_STREAM=0`에서 `STREAM.text()`가 실패를 숨기고 성공 반환 | `ERROR` 시 반환값 수정 + `/api/text`·WS `adb input text` 폴백 |
| 뷰어가 검은 화면으로 멈춤 | `<img src="/mjpeg">`가 숨김/전환 후 재연결되지 않음 | `fetch + ReadableStream → canvas` + 1.5초 watchdog |
| 화면이 자동으로 안 꺼짐 | Waydroid 이미지에서 PowerManager 타임아웃 슬립이 동작 안 함 | 뷰어 `AUTO_SLEEP_SECONDS=120` → `keyevent 223`/`26` |
| "Backed up"인데 점선 원 + 위쪽 화살표 아이콘 | 백업 ON 이전 기기 DB에 잡힌 기존 파일(`content_hash=NULL`) | 그대로 두거나(3일 창이라 목록에서 빠짐) 앱 데이터 초기화 후 재로그인 |
| 초기 대량 업로드 때 CPU 180 % 돌파 | `.mp4` 소프트웨어 MediaCodec + GC | 정상 동작. 인덱싱 끝날 때까지 기다리거나 밤에 돌리기 |
| `gphotos0.db-wal`이 1 GB 넘게 쌓임 | Google 포토 장시간 실행 중 SQLite WAL 체크포인트 지연 | Sync 탭 **포토 재기동**(`POST /api/sync/photos/restart`) → 강제 종료 시 WAL 0 B로 정리 |

자세한 내용과 로그·명령은 **[docs/troubleshooting.md](docs/troubleshooting.md)** 에 있습니다.

---

## 알아둘 것 · 한계

- **Google 계정 정책은 언제든 바뀔 수 있습니다.** Pixel 기기 스푸핑을 통한 무제한 백업은 Google이 보증하지 않는 방식이며, 계정 제재·백업 중단·용량 차감 같은 변화가 있을 수 있습니다. 신뢰할 수 있고 잃어도 감수할 수 있는 계정에서만 사용하세요.
- 기기 스푸핑은 Google 포토 프로세스 안에서만 일어납니다(`GPhotosUnlimited`). 시스템 전체를 Pixel로 바꾸는 것이 아닙니다.
- **새로 들어오는 파일**만 자동 업로드됩니다. 백업 ON 이전에 쌓인 backlog는 자동으로 풀리지 않았습니다.
- 5분 주기 mtime 스캔은 NFS에서 단순·복구 가능하다는 장점이 있지만 NAS HDD 절전을 깨울 수 있습니다. 필요하면 `/etc/gshare-sync.conf`(또는 뷰어 Sync 탭)에서 `max_age_days`·`interval_min`을 조정하세요.
- 이 저장소의 스크립트는 개인 홈랩에서 검증한 설정 예시입니다. IP·경로·계정은 각자 환경에 맞게 바꿔 쓰세요. 이 저장소에는 비밀번호·토큰·개인 계정 정보가 들어 있지 않습니다.
- Google 포토 앱 APK를 직접 받는 경우 **APKPure 같은 미러도 서명을 확인**하세요. 2026-12 기준 `8.4.0.1038368332` universal APK의 v2 인증서 DER SHA-256은 `3d7a1223019aa39d9ea0e3436ab7c0896bfb4fb679f4de5fe7c23f326c8f994a` (`O=Google, Inc`)로 Play 스토어 설치본과 같았습니다.

---

## Credits & references

- [waydroid/waydroid](https://github.com/waydroid/waydroid) — Waydroid 1.6.3 (LineageOS 20 GAPPS)
- [AmanCode22/waydroidsu](https://github.com/AmanCode22/waydroidsu) — `wsu` 2.0.0
- [Jordan231111/KitsuneMagisk](https://github.com/Jordan231111/KitsuneMagisk) — KitsuneMagisk Next (Zygisk)
- [Rev4N1/GPhotosUnlimited](https://github.com/Rev4N1/GPhotosUnlimited) — Google Photos Unlimited Backup v4 / v5
- [Genymobile/scrcpy](https://github.com/Genymobile/scrcpy) — `scrcpy-server` v5.1 (H.264 경로; 이 환경에서는 비활성)
- [openatx/uiautomator2](https://github.com/openatx/uiautomator2) — `u2.apk` (고속 UI 덤프 데몬)
- [Pillow](https://python-pillow.org/) — MJPEG JPEG 인코딩

## License

[MIT](LICENSE)
