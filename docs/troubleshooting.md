# Troubleshooting — 실제로 부딪힌 문제와 해결

이 문서는 RPi4(arm64)와 Proxmox LXC(amd64)에서 구축·운영하며 실제로 만난 문제, 원인, 진단 명령, 해결을 정리한 것입니다.
표기: `<CT111>` 등은 예시이며 각자 환경의 컨테이너·호스트 이름으로 바꿔 읽으세요.

---

## 1. 컨테이너가 20초 뒤 STOPPED — `lmkd` 재부팅 루프

- **증상**: `waydroid status`가 잠깐 RUNNING이었다가 STOPPED. `/var/lib/waydroid/waydroid.log`에
  `critical process 'lmkd' exited 4 times before boot completed` / `InitFatalReboot`.
- **원인**: Raspberry Pi 커널은 `CONFIG_PSI=y` + `CONFIG_PSI_DEFAULT_DISABLED=y`라 `/proc/pressure/`가 없습니다.
  Android 13 `lmkd`가 PSI 파일을 못 읽고 종료 → init이 컨테이너를 재부팅.
- **확인**: `ls /proc/pressure/` → `No such file or directory`.
- **해결**: `/boot/firmware/cmdline.txt` 끝에 `psi=1` 추가 후 재부팅. `ls /proc/pressure/` → `cpu io memory`.

---

## 2. Google 로그인 타임아웃 — NAT 규칙 누락

- **증상**: Google 로그인 화면이 `Timed-out. Loading took too long.`로 실패. 컨테이너에서 DNS는 되는데
  `ping 8.8.8.8`·`ping accounts.google.com`이 **100 % packet loss**.
- **원인**: RPi Debian 13 커널에 레거시 `ip_tables` 모듈이 없어 `waydroid-net.sh`(기본 `LXC_USE_NFT="false"`, `iptables-legacy`)가
  NAT/forward 규칙을 못 넣습니다. `nft list table ip lxc`에 `lxcbr0`(10.0.3.0/24) 규칙만 있고 `waydroid0`(192.168.240.0/24) 규칙이 없음.
- **해결**:
  1. `scripts/patches/apply-waydroid-net-nft-patch.sh` 로 `LXC_USE_NFT="true"`.
  2. `scripts/waydroid-nat-fix.sh` + `waydroid-nat-fix.service` 설치·활성화 — `ip lxc postrouting` masquerade,
     `inet lxc input`(53·67), `inet lxc forward`(waydroid0) 규칙을 멱등하게 보정.
- **확인**: 컨테이너 안 `ping 8.8.8.8` / `ping accounts.google.com` 0 % loss (실측 29 ms).

---

## 3. 화면이 꺼지면 adb·뷰어 입력이 멈춤 — `suspend_action=none`인데 `lxc-freeze`

- **증상**: 화면이 절전(Asleep)에 들어가면 `adb`가 응답하지 않고 뷰어의 `input keyevent 224`(깨우기)도 닿지 않음.
  `/var/lib/waydroid/waydroid.log`에 `lxc-freeze` 기록.
- **원인**: Waydroid 1.6.3 `hardware_manager.py`는 `suspend_action == "stop"`만 특별 처리하고 나머지(=`none` 포함)는
  `container_manager.freeze()`를 호출합니다.
- **해결**: `scripts/patches/apply-waydroid-suspend-patch.sh` (diff: `scripts/patches/waydroid-suspend-none.diff`).
  `none`이면 아무 것도 하지 않음. `.orig` 백업을 남기고 멱등.
- **확인**: 화면 OFF 상태에서 `lxc-info -P /var/lib/waydroid/lxc -n waydroid -sH` → `RUNNING`, `adb devices` 정상.

---

## 4. H.264(scrcpy)가 실패한다 — `MediaCodec 0x80001001` → `VIDEO_STREAM=0`

- **증상**: `waydroid-viewer` 저널에 `CodecException`이 쏟아짐(15:00~15:55 구간 **680건**). scrcpy-server가
  `max_size 1248 → 1024 → 800`으로 재시도하다 EOF → 1.5초 후 재시작. 약 20초 주기로 무한 반복.
  CPU(OMX/media 13~24 %)·온도(80~83 °C)·load(7.5) 상승.
- **원인**: 이 Waydroid 이미지/커널에는 동작하는 하드웨어 H.264 인코더(OMX HAL)가 없어 `MediaCodec.configure`가
  `Error 0x80001001`로 실패.
- **해결**: 유닛에 `Environment=VIDEO_STREAM=0`. `main()`이 `STREAM.run()` 대신 `STREAM.meta_loop()`만 띄워
  `focus` 상태는 계속 갱신하고, 화면은 MJPEG(`/mjpeg`, adb `screencap` 반복, 약 5 fps)·RPC 스크린샷 전용으로 동작.
  - 변경 후: `CodecException` **0건**, scrcpy-server 프로세스 없음, `/api/rpc/tap`·`key`는 `method="adb"` 폴백으로 200.
  - PVE 온도 82 → 67~72 °C, load 5.85 → 1.19 (재부팅 후 수면).
  - 화질 선택 드롭다운(보통/선명/원본 = 1080/1620/2400)은 H.264 전용이라 MJPEG에서는 무시됩니다(`MJPEG_W=720` 고정).
    이 저장소의 `viewer/index.html`은 그 컨트롤을 제거했습니다.
- **참고**: 코드 기본값은 `VIDEO_STREAM=1`이라 H.264가 되는 환경에서는 그대로 라이브 스트림을 쓸 수 있습니다.

---

## 5. `VIDEO_STREAM=0`에서 영문 텍스트가 안 들어감 — `STREAM.text()` 반환값 버그

- **증상**: 뷰어 텍스트 입력칸에서 `abc123` 등을 전송해도 기기에 안 들어감. `adb shell input text` 자체는 정상(RC=0).
- **원인**: `STREAM.text()`의 ASCII 분기가 `self._send_ctrl(...)`(제어 소켓) 반환값을 무시하고 실패해도 `return 0, ""`을
  돌려주고 있었습니다. `VIDEO_STREAM=0`에는 제어 소켓이 없어 항상 실패하는데도 성공으로 처리 →
  WS 핸들러의 `if rc and not self._adb_text_fallback(s)` 분기가 실행되지 않음. `/api/text` 핸들러에도 폴백이 없었습니다.
- **해결**(라이브 패치 반영, 이 저장소의 `viewer/app.py`에 포함):
  - ASCII 분기에서 `inject_key("enter")` 또는 `_send_ctrl()` 실패 시 `(3, "텍스트 전송 실패(제어 채널 없음)")` 반환.
  - WS `text`·HTTP `/api/text` 모두 실패 시 `_adb_text_fallback(s)` 호출 — 공백을 `%s`로 바꿔 `adb shell input text` 실행.
- **한계**: 폴백은 ASCII(`[\x20-\x7e\n]`)만 지원합니다. 한글은 scrcpy 제어 채널의 클립보드+PASTE가 필요하므로
  `VIDEO_STREAM=0`에서는 전송되지 않습니다.

---

## 6. 뷰어 검은 화면 / 탭 전환 후 멈춤 — `<img src="/mjpeg">` → `fetch + ReadableStream → canvas`

- **증상**: 뷰어가 검은 화면이거나, 다른 탭에 갔다 돌아오면 화면이 멈춘 채 갱신되지 않음. 서버는 정상(`/mjpeg`가 유효한 JPEG 흐름).
- **원인**: MJPEG을 `<img src="/mjpeg">`로 표시하면 브라우저가 스트림 종료·탭 숨김·네트워크 끊김 후 재요청을 하지 않거나
  죽은 이미지를 그대로 들고 있는 경우가 있습니다.
- **해결**(`viewer/index.html`): `fetch('/mjpeg?w=720&t=…')` + `res.body.getReader()`로 `--frame` 경계를 파싱해
  `createImageBitmap` → canvas에 그립니다. 1.5초 간격 `mjpegWatchdog`이
  - 연결이 없거나 6초 넘게 프레임이 없으면 재연결, 10초 넘게 그리지 못하면 디코딩 큐를 비우고 재연결,
  - `visibilitychange`(복귀)·`pageshow`(bfcache)·`online`에서도 재연결합니다.
- **참고**: CT111에서는 `DOCUMENT`가 숨겨질 때 연결을 끊고, 돌아오면 다시 연결하는 처리까지 확인했습니다.

---

## 7. 화면 자동 꺼짐(`screen_off_timeout`)이 동작하지 않음 → `AUTO_SLEEP_SECONDS`

- **증상**: `screen_off_timeout=60000`을 줘도 60초가 지나도 화면이 켜진 채(`mWakefulness=Awake`, `mState=ON`)입니다.
- **원인**: 이 Waydroid/LineageOS 이미지에서 PowerManager 타임아웃 슬립 경로가 동작하지 않습니다.
  60초 경과 후 `userActivitySummary`가 `0x4(DREAM)` → `0x0`까지 가지만 실제 슬립으로 이어지지 않음(`mStayOn=false`).
- **해결**: 뷰어의 `PowerManager` + `AUTO_SLEEP_SECONDS=120`.
  - 깨우기: `Asleep`일 때만 `input keyevent 224`(WAKEUP). 트리거: `?view=screen`/`?tab=screen`/`#screen`으로 연 `GET /`·`/index.html`, `/mjpeg` 연결 시작,
    입력(WS touch/swipe/key/text/scroll, RPC tap/longpress/swipe/text/key/app, legacy `/api/tap|swipe|key|text`, `/api/screen_on`).
    기본 `GET /`는 Sync 탭으로 열리며 `POWER.note_activity`를 호출하지 않습니다(화면 미깨움). Sync 탭의 `/api/sync/*` 조회·설정 변경·포토 재기동도 깨우지 않습니다.
  - 재우기: 마지막 활동(스트림 종료·입력·페이지) 후 120초 경과 && 활성 `/mjpeg` 스트림 0일 때만.
    `Awake` 확인 후 `keyevent 223`(SLEEP) → 0.3초 간격 최대 4회 확인, 그래도 `Awake`면 `26`(POWER 토글) 폴백.
  - 상태 조회(`/api/status`, `/api/ping`, `/api/rpc/status|ui|screenshot`, `/frame.png`)는 깨우지 않습니다.
  - `/api/status`의 `power` 블록(`wakefulness`, `idle_seconds`, `wake_count`, `sleep_count`, `last_reason`…)에서 확인.
  - 실측: `auto-sleep: keyevent 223 (idle 121s) -> Asleep`, 스트림 연결 시 `auto-wake: keyevent 224 (mjpeg) -> Awake`.
- **백업과의 관계**: 화면이 꺼져(Asleep) 있어도 Google 포토 업로드는 정상입니다(스캔 브로드캐스트 → 업로드 약 13초).

---

## 8. 스푸핑 문구가 안 보임 · FGP 로그가 조용함

- **증상 ①**: 모듈을 설치했는데 Google 포토 백업 설정에 무제한 문구가 없음.
  - 문구는 **백업이 켜진 상태에서만** 노출됩니다. OFF 화면에는 "Backup is off"만 보입니다.
    리소스 이름: `photos_cloudstorage_oq_backup_from_this_pixel_is_unlimited_learn_more`
    ("This %s can back up unlimited photos and videos at no charge." — `%s` = `Build.MODEL`).
  - 백업 토글을 ON 하면 **"Backup is on"** 과 **"This Pixel can back up unlimited photos & videos at no charge."**가 나타납니다.
  - 모듈을 새로 설치·활성화한 뒤에는 **Google 포토를 강제 종료 후 다시 실행**(또는 재부팅)해야 zygisk가 주입됩니다.
- **증상 ②**: `logcat -s FGP/Native FGP/Java`에 아무것도 안 나옴.
  - 모듈 기본 `fgp.prop`의 **`verboseLogs=0`** 때문에 정상 동작 중에도 로그가 조용합니다. 로그가 없다고 실패가 아닙니다.
  - 디버깅 시 `/data/adb/modules/unlimitedphotos/fgp.prop`(또는 `custom.fgp.prop`)의 `verboseLogs=1` → 재부팅 후 Google 포토 실행.
    확인 예: `FGP/Java: [MODEL]: … -> Pixel`, `[BRAND]: waydroid -> google`, `[DEVICE]: … -> sailfish`,
    `[RELEASE]: 13 -> 9`, `[SDK]: 33 -> 28`, `[com.google.android.apps.photos.NEXUS_PRELOAD]: false -> true (fgp.prop)`.
  - 확인 후 `verboseLogs=0`으로 되돌리기.

---

## 9. 초기 대량 동기화 때 CPU가 181 %까지 — 멈춤이 아님

- **증상**: 처음 대량의 영상(약 957 MB, `.mp4`)이 들어올 때 Google 포토 CPU가 181 % 안팎(2코어 한도 200 %)까지 오르고
  온도·load가 튐. 화면이 멈춘 것처럼 보일 수 있음.
- **원인**: 소프트웨어 `MediaCodec`(하드웨어 인코더/디코더 없음)로 영상을 디코딩·썸네일링하고 GC 압력이 커집니다.
  정상 동작이며 네트워크·freeze 버그가 아닙니다. Photos 로컬 검색 인덱싱(`ptz-bgd-1-SEARC`, SQLite FTS)도 1~2코어를
  20분 가까이 잡습니다(수면 중에도 계속된 뒤 재부팅으로 종료).
- **대응**: 인덱싱이 끝날 때까지 기다리거나 야간에 대량 동기화를 돌립니다. H.264 루프를 껐는지 확인하고(`VIDEO_STREAM=0`),
  RAM 한도(3코어/4 GB 권장)를 지킵니다.

---

## 10. "Backed up"인데 점선 원 + 위쪽 화살표 아이콘 — 초기 backlog

- **증상**: 이미 예전에 올라간 사진인데 Google 포토 프로필에 `Getting ready to back up • 93 items left`가 계속 보이고,
  사진마다 점선 원 + 위 화살표(업로드 대기) 아이콘이 붙어 있음. 새 사진은 정상 업로드(구름 아이콘).
- **원인**: `gphotos0.db`를 읽기 전용 조회해 보면
  - `local_media` 97행 중 `is_backup_processed=1`은 4행, **93행이 `content_hash=NULL`**,
  - `backup_queue`·`upload_requests`·`upload_batch`·`backup_progress`·`backup_folders` 모두 0행,
  - 성공한 2행만 `backup_item_status`(state=1, media_key `AF1Qip…`)가 있음.
  기존 VM/다른 기기에서 이미 올라간 사진이라도 이 Waydroid 인스턴스에는 로컬 DB 기록이 없고, **백업 ON 이전에 유입된 파일**은
  해시 계산 단계에서 멈춰 있습니다(대부분 영상에서 멈추는 것으로 의심).
- **대응**:
  - 새로 들어오는 파일은 정상(스캔 브로드캐스트 → 업로드 13초). 3일 창이 지나면 `DCIM/gshare`에서 빠지므로 목록에서도 사라집니다.
  - 또는 백업 OFF → Google 포토 앱 데이터 초기화 → 재로그인 → 백업 ON (시도해 볼 수 있으나 데이터 삭제 동반, 미검증).
  - 카운터가 한 번 `29 items left`로 보였다가 재부팅 후 93으로 돌아온 적이 있음 — DB는 93 unprocessed 그대로, 표시상 카운터만 줄어든 상태였습니다.

---

## 11. `mtime` 5분 스캔 vs `inotify`

| 항목 | mtime 스캔 (`gshare-sync.py`) | NAS `inotify` 이벤트 |
|---|---|---|
| 반응 속도 | 최대 5분(타이머) + 스캔 1.2초(95개) | 수 초 |
| 구현 | NFS ro 마운트만 있으면 됨. 외부 에이전트 불필요 | NAS에서 inotify를 받아 호스트로 전달(웹훅·에이전트·SMB 등) 필요. NFS 너머로 inotify는 전달 안 됨 |
| 누락 복구 | 주기적으로 전체 재확인 → 누락에 강함 | 이벤트 유실 시 그 파일은 영영 안 잡힘 |
| NAS HDD 절전 | 5분마다 NFS `stat`/`readdir` → 디렉터리 mtime 캐시가 풀리면 HDD가 깨어날 수 있음 | 새 파일이 있을 때만 접근 |
| 부하 | 작음(디렉터리 mtime으로 가지치기: 최근 수정 디렉터리만 내려감) | 매우 작음 |

절충: `/etc/gshare-sync.conf`(또는 뷰어 Sync 탭)에서 `interval_min`을 15~30분으로 늘리거나 `max_age_days`를 줄이기, 연/월 폴더 구조를 활용해 `max_depth`를 조정.
안정성(누락 복구)이 필요하면 mtime 스캔을 유지하는 편이 낫습니다.

---

## 12. GPhotosUnlimited v5를 amd64에 설치하면 동작하지 않음

- **증상**: 모듈이 `active`로 안 뜨거나 스푸핑 문구가 안 보임.
- **원인**: v5에서 **`zygisk/x86_64.so` 지원이 제거**되었습니다(arm64-v8a, armeabi-v7a만 포함). v4에만 `x86.so`·`x86_64.so`가 있습니다.
- **해결**: arm64(RPi4)는 **v5**, amd64(Proxmox LXC)는 **v4**를 설치하세요.

---

## 13. `wsu status`에 `zygisk: disabled`로 보임

- **증상**: `wsu zygisk enable` 후 `wsu status`가 `zygisk: disabled`라고 표시.
- **원인**: wsu 표시 버그(arm64/x86_64 모두). 실제 상태는 Magisk 쪽이 맞습니다.
- **확인**: `wsu su -- magisk --zygisk-status` → `{"model":"single-provider","module_api":5,"boot_ready":true,"builtin_configured":true,"builtin_enabled":true,"injection_requested":true,…}`,
  zygote64의 `/proc/<pid>/maps`에 `libzygisk.so` 3개 매핑.

---

## 14. 컨테이너 OOM — `/tmp`는 tmpfs

- **증상**: `gphotos0.db`(860 MB)를 `/tmp`에 복사하던 중 컨테이너가 cgroup OOM으로 멈춤(`pct start 111`로 복구).
- **원인**: LXC `/tmp`는 tmpfs(7.7 GB)이고 사용량이 컨테이너 메모리 한도(당시 3072 MB + swap 512 MB)에 합산됩니다.
  Android는 lxcfs가 없으면 호스트 RAM(15.7 GB)을 자기 메모리로 인식(`MemTotal 15,701 MB`)하지만 실제 한도는 cgroup이 겁니다.
- **대응**: 큰 파일을 `/tmp`에 두지 말고, SQLite는 복사 없이 읽기 전용 URI로 직접 조회:
  `sqlite3 "file:…/gphotos0.db?mode=ro"`. `pct exec 111 -- cat /sys/fs/cgroup/memory.current` 주의 깊게 보기.

---

## 15. Google 포토 APK 미러 서명 확인

- Play 스토어 대신 APK 미러(APKPure 등)에서 받았을 때 `apksigner verify --print-certs` 결과가
  SHA-256 `3d7a1223019aa39d9ea0e3436ab7c0896bfb4fb679f4de5fe7c23f326c8f994a` (`O=Google, Inc`)인지 대조하세요
  (실측 `8.4.0.1038368332` universal APK, 225,241,017 B, Play 스토어 설치본과 동일 서명).

---

## 16. 뷰어 MJPEG의 해상도/화질

- `VIDEO_STREAM=0`의 `/mjpeg`는 `MJPEG_W=720`(요청 `?w=720`) 고정 + `MJPEG_INTERVAL=0.20`초 + `MJPEG_QUALITY=72`입니다.
  H.264용 `max_size`(`1080/1620/2400`)와 화질 드롭다운(`qSel`)은 MJPEG에서 아무 효과가 없어 이 저장소의 UI에서는 제거했습니다.
  화질을 바꾸려면 유닛의 `MJPEG_INTERVAL`·`MJPEG_QUALITY` 환경변수를 조정하세요.

---

## 17. `gphotos0.db-wal`이 GB 단위로 쌓임 — Sync 탭에서 포토 재기동

- **증상**: Google 포토 `databases/gphotos0.db-wal`이 수백 MB~GB로 커집니다(실측 1.8 GB).
  SD 여유·메모리 압박이 커지고 Photos CPU 사용이 높게 유지됩니다.
- **원인**: Google 포토가 장시간 실행되며 SQLite WAL 체크포인트가 바로 정리되지 않은 상태입니다.
- **해결**: 뷰어 **Sync 탭 → 포토 재기동**(`POST /api/sync/photos/restart`)을 누릅니다.
  `am force-stop com.google.android.apps.photos` 후 `HomeActivity`를 다시 띄우며, WAL을 정리합니다(실측 1.8 GB → 17 KB).
  화면을 깨우지 않고 FGP 스푸핑도 재적용됩니다. 백업 설정은 그대로 유지됩니다.
  수동으로 할 때: `adb shell am force-stop com.google.android.apps.photos && adb shell am start -n com.google.android.apps.photos/.home.HomeActivity`.

---

## 18. 뷰어를 기본 주소로 열면 Sync 탭이 먼저 뜸 — `?view=screen`

- **증상**: 예전에는 루트 주소(`/`)를 열면 화면이 바로 보였는데 지금은 Sync 탭이 열립니다.
- **의도된 동작**: 기본 탭을 **Sync**로 두어 상태 조회만으로는 기기를 깨우지 않습니다(탭 순서 `Sync | 화면`, 초기 `tabSync.on`).
  화면을 바로 열려면 `?view=screen`(또는 `?tab=screen`·`#screen`)을 붙이거나 `화면` 탭을 누르세요.
  Sync 탭에서는 MJPEG 스트림을 연결하지 않고(`/mjpeg` 중단) 15초 간격으로 `/api/sync/status`·`/api/sync/photos`만 갱신합니다.
