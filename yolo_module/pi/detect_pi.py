#!/usr/bin/env python3
"""
드론 탐지 부품 (라즈베리파이 5 + AI HAT / 맥·PC 테스트 겸용)
검출기·카메라·단안 판정·부저/UDP 경고. 메인 루프는 modules/run.py (--mode mono)

  # Pi + Hailo
  python3 detect_pi.py --backend hailo --hef drone.hef --source picam --show
  # 맥/PC 웹캠 테스트 (Hailo 없이)
  python3 detect_pi.py --backend ultralytics --weights best.pt --source 0 --show
  (= python3 ../../modules/run.py --mode mono ...)

경고 레벨: 0 CLEAR / 1 DETECTED(추적 확정) / 2 WARNING(접근 중 or 가까움)
"""
import json
import socket
import sys
import time
from collections import defaultdict, deque
from pathlib import Path

import cv2
import numpy as np

LEVEL_NAME = {0: "CLEAR", 1: "DETECTED", 2: "WARNING"}
LEVEL_COLOR = {0: (0, 200, 0), 1: (0, 200, 255), 2: (0, 0, 255)}  # BGR


# ---------------------------------------------------------------- 전처리
def letterbox(img, new_w, new_h, pad=114):
    """비율 유지 리사이즈 + 패딩 (YOLO 학습 때랑 같은 방식)"""
    h, w = img.shape[:2]
    r = min(new_w / w, new_h / h)
    nw, nh = int(round(w * r)), int(round(h * r))
    out = np.full((new_h, new_w, 3), pad, np.uint8)
    dx, dy = (new_w - nw) // 2, (new_h - nh) // 2
    out[dy:dy + nh, dx:dx + nw] = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
    return out, r, dx, dy


# ---------------------------------------------------------------- 검출기
class HailoDetector:
    """HailoRT 5.x InferModel API (AI HAT+ 2 / Hailo-10H는 예전 VStreams API 미지원)
    HEF는 Hailo Model Zoo로 NMS 포함 컴파일했다고 가정
    (출력: HAILO_NMS_BY_CLASS, get_buffer()가 클래스별 (N,5) [ymin, xmin, ymax, xmax, score], 0~1 정규화)"""

    RUN_TIMEOUT_MS = 1000

    def __init__(self, hef_path, conf):
        from hailo_platform import VDevice, FormatType
        self.conf = conf
        self.device = VDevice()
        self.model = self.device.create_infer_model(hef_path)
        self.model.input().set_format_type(FormatType.UINT8)
        # NMS 출력은 FLOAT32로 받아야 함 (기본 형식 버퍼로는 크기 불일치로 run 실패)
        self.model.output().set_format_type(FormatType.FLOAT32)
        self.in_h, self.in_w = self.model.input().shape[:2]
        self.input_size = (self.in_w, self.in_h)   # (W, H) TiledDetector가 조각 크기로 씀
        self._cfg_ctx = self.model.configure()
        self.cm = self._cfg_ctx.__enter__()
        self.bindings = self.cm.create_bindings()
        self.out_buf = np.empty(self.model.output().shape, np.float32)
        self.bindings.output().set_buffer(self.out_buf)

    def detect(self, frame_bgr):
        rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        img, r, dx, dy = letterbox(rgb, self.in_w, self.in_h)
        self.bindings.input().set_buffer(np.ascontiguousarray(img))
        self.cm.run([self.bindings], self.RUN_TIMEOUT_MS)
        out = self.bindings.output().get_buffer()   # 클래스별 (N,5) 배열 리스트
        boxes, scores, classes = [], [], []
        for c, dets in enumerate(out):
            for y1, x1, y2, x2, s in np.asarray(dets).reshape(-1, 5):
                if s < self.conf:
                    continue
                # 정규화 → 입력(640) 픽셀 → 원본 프레임 픽셀
                bx = np.array([x1 * self.in_w - dx, y1 * self.in_h - dy,
                               x2 * self.in_w - dx, y2 * self.in_h - dy]) / r
                boxes.append(bx); scores.append(s); classes.append(c)
        return np.array(boxes).reshape(-1, 4), np.array(scores), np.array(classes, dtype=int)

    def close(self):
        self._cfg_ctx.__exit__(None, None, None)
        self.device.release()


class UltralyticsDetector:
    """Hailo 없이 CPU/MPS로 테스트할 때"""

    def __init__(self, weights, imgsz, conf):
        from ultralytics import YOLO
        self.model, self.imgsz, self.conf = YOLO(weights), imgsz, conf
        self.input_size = (imgsz, imgsz)

    def detect(self, frame_bgr):
        b = self.model.predict(frame_bgr, imgsz=self.imgsz, conf=self.conf, verbose=False)[0].boxes
        return b.xyxy.cpu().numpy(), b.conf.cpu().numpy(), b.cls.cpu().numpy().astype(int)

    def close(self):
        pass


# ---------------------------------------------------------------- 카메라
class Camera:
    def __init__(self, source, size):
        if source == "picam":
            from picamera2 import Picamera2
            self.cam = Picamera2()
            # picamera2의 RGB888은 메모리상 BGR 순서라 OpenCV에 바로 씀
            self.cam.configure(self.cam.create_video_configuration(main={"size": size, "format": "RGB888"}))
            self.cam.start()
            self.kind = "picam"
        else:
            self.cap = cv2.VideoCapture(int(source) if source.isdigit() else source)
            self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, size[0])
            self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, size[1])
            self.kind = "cv"

    def read(self):
        if self.kind == "picam":
            return self.cam.capture_array()
        ok, f = self.cap.read()
        return f if ok else None

    def close(self):
        if self.kind == "picam":
            self.cam.stop()
        else:
            self.cap.release()


# ---------------------------------------------------------------- 판정
class ThreatJudge:
    """
    - min_hits 프레임 이상 추적돼야 '확정' (새/노이즈 1~2프레임 오탐 거르기)
    - grow_window초 전보다 bbox 면적이 grow_ratio배 이상 → 접근 중
    - 화면 대비 면적 near_area 이상 → 가까움
    """

    def __init__(self, min_hits=5, grow_window=1.0, grow_ratio=1.3, near_area=0.02, forget=2.0,
                 hold_s=1.0, warn_hold_s=1.5):
        self.min_hits, self.grow_window, self.grow_ratio = min_hits, grow_window, grow_ratio
        self.near_area, self.forget = near_area, forget
        # 검출이 한두 프레임 끊겨도 경고가 깜빡이지 않도록 마지막 상태를 잠깐 유지
        self.hold_s, self.warn_hold_s = hold_s, warn_hold_s
        self.state = {}       # tid -> (마지막 확인 시각, track dict)
        self.warn_until = {}
        self.hist = defaultdict(deque)  # track_id -> deque[(t, 면적비)]
        self.last_seen = {}

    def update(self, dets, frame_hw, now):
        H, W = frame_hw
        level, tracks = 0, []
        if dets.tracker_id is not None:
            for xyxy, conf, tid in zip(dets.xyxy, dets.confidence, dets.tracker_id):
                if tid < 0:  # 트래커가 아직 확정 안 한 검출
                    continue
                x1, y1, x2, y2 = xyxy
                area = max(0.0, (x2 - x1) * (y2 - y1)) / (W * H)
                h = self.hist[tid]
                h.append((now, area))
                self.last_seen[tid] = now
                while h and now - h[0][0] > 3.0:
                    h.popleft()
                if len(h) < self.min_hits:
                    continue
                cur = float(np.median([a for _, a in list(h)[-3:]]))  # 3프레임 중앙값으로 흔들림 완화
                past = [a for t, a in h if now - t >= self.grow_window]
                approaching = bool(past) and bool(cur / max(past[-1], 1e-9) >= self.grow_ratio)
                if approaching or cur >= self.near_area:
                    self.warn_until[tid] = now + self.warn_hold_s
                lvl = 2 if now < self.warn_until.get(tid, 0) else 1
                self.state[tid] = (now, dict(id=int(tid) + 1, conf=round(float(conf), 3),   # 보이는 번호는 1부터 (detect_stereo와 같게)
                                             box=[round(float(v), 1) for v in xyxy],
                                             area=round(cur, 5), approaching=approaching, level=lvl))
        # 이번 프레임에 안 잡혔어도 hold_s 이내에 확인된 표적은 유지
        for tid, (t, tr) in list(self.state.items()):
            if now - t > self.hold_s:
                self.state.pop(tid)
                continue
            if now - t > 0 and tr["level"] == 2 and now >= self.warn_until.get(tid, 0):
                tr["level"] = 1
            level = max(level, tr["level"])
            tracks.append(tr)
        for tid in [k for k, t in self.last_seen.items() if now - t > self.forget]:
            self.hist.pop(tid, None)
            self.last_seen.pop(tid)
            self.warn_until.pop(tid, None)
        return level, tracks


# ---------------------------------------------------------------- 경고 출력
class Alerter:
    def __init__(self, udp=None, buzzer_pin=None, rate_hz=5):
        self.sock = self.addr = None
        if udp:
            host, port = udp.split(":")
            self.addr = (host, int(port))
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.buzzer = None
        if buzzer_pin is not None:
            from gpiozero import Buzzer
            self.buzzer = Buzzer(buzzer_pin)
        self.level, self.last_send, self.period = 0, 0.0, 1.0 / rate_hz

    def update(self, level, tracks, now):
        changed = level != self.level
        if changed:
            print(f"[{time.strftime('%H:%M:%S')}] {LEVEL_NAME[self.level]} -> {LEVEL_NAME[level]} "
                  f"ids={[t['id'] for t in tracks]}")
            if self.buzzer:
                self.buzzer.off()
                if level == 2:
                    self.buzzer.beep(on_time=0.1, off_time=0.1)
                elif level == 1:
                    self.buzzer.beep(on_time=0.1, off_time=0.9)
            self.level = level
        if self.sock and (changed or (level > 0 and now - self.last_send >= self.period)):
            msg = {"t": now, "level": level, "tracks": tracks}
            self.sock.sendto(json.dumps(msg).encode(), self.addr)
            self.last_send = now

    def close(self):
        if self.buzzer:
            self.buzzer.off()


class TiledDetector:
    """먼(작은) 드론용 --tile: 화면 전체 + 모델 입력 크기의 조각들을 따로 검출해서 합침
    조각을 모델 입력 모양(W×H) 그대로 잘라서 축소 없이 1:1로 넣음 → 프레임 해상도를 올린 만큼 드론이 크게 보임
      FHD 1920x1080 + 736x1280 모델: 1280x736 조각 2x2 = 4개 (통째로면 0.67배)
      720p 1280x720 + 640 모델     : 640x640 조각 3x2 = 6개 (통째로면 0.5배)
      프레임이 모델 입력 안에 다 들어가면 (720p + 736x1280 모델) 조각 없이 한 번만 검출
    조각은 화면을 빈틈없이 덮도록 가로·세로로 고르게 배치하고, 이웃 조각끼리 최소 overlap px 겹침
    (overlap ≥ 먼 드론 크기면 조각 경계에 걸린 드론도 어느 한 조각엔 온전히 들어감)
    조각 경계에 잘린 박스는 버리고(다른 조각·전체에서 온전히 잡힘) 겹친 박스는 하나로
    tile_size=(W, H)로 조각 크기를 직접 정할 수 있음 (예: 640 모델에서 720x720 → 조각 수 줄이고 0.89배)"""

    def __init__(self, det, tile_size=None, overlap=64):
        self.det = det
        self.tile_size = tile_size or getattr(det, "input_size", None) or (640, 640)
        self.overlap = overlap
        self._logged = None   # 조각 배치를 처음 한 번만 출력

    @staticmethod
    def _starts(length, tile, overlap):
        """길이 length를 tile 크기 조각으로 덮는 시작 좌표들 (양 끝은 화면 끝에 맞춤)"""
        if length <= tile:
            return [0]
        n = int(np.ceil((length - overlap) / max(tile - overlap, 1)))
        return [int(round(v)) for v in np.linspace(0, length - tile, max(n, 2))]

    def _grid(self, h, w):
        tw, th = min(self.tile_size[0], w), min(self.tile_size[1], h)
        xs = self._starts(w, tw, self.overlap)
        ys = self._starts(h, th, self.overlap)
        if (h, w) != self._logged:
            self._logged = (h, w)
            n = len(xs) * len(ys)
            print(f"[tile] 프레임 {w}x{h}, 조각 {tw}x{th} x {n}개"
                  + (" (+전체 1번)" if n > 1 else " → 조각 없이 전체만 검출"))
        return tw, th, xs, ys

    @property
    def conf(self):                       # detect_stereo가 오른쪽 카메라 기준을 잠깐 바꿀 때 그대로 전달
        return self.det.conf

    @conf.setter
    def conf(self, v):
        self.det.conf = v

    def detect(self, frame):
        h, w = frame.shape[:2]
        tw, th, xs, ys = self._grid(h, w)
        parts = [self.det.detect(frame)]   # 전체: 조각보다 큰(가까운) 드론용
        if len(xs) * len(ys) == 1:         # 조각 1개 = 전체 화면 → 같은 검출을 또 할 필요 없음
            return parts[0]
        for y0 in ys:
            for x0 in xs:
                b, s, c = self.det.detect(np.ascontiguousarray(frame[y0:y0 + th, x0:x0 + tw]))
                b = np.asarray(b, np.float64).reshape(-1, 4).copy()
                b[:, [0, 2]] += x0
                b[:, [1, 3]] += y0
                # 화면 끝이 아닌 조각 경계에 닿은 박스 = 잘린 드론 → 버림
                cut = (((x0 > 0) & (b[:, 0] <= x0 + 2)) | ((x0 + tw < w) & (b[:, 2] >= x0 + tw - 2)) |
                       ((y0 > 0) & (b[:, 1] <= y0 + 2)) | ((y0 + th < h) & (b[:, 3] >= y0 + th - 2)))
                parts.append((b[~cut], np.asarray(s)[~cut], np.asarray(c)[~cut]))
        b = np.concatenate([np.asarray(p[0], np.float64).reshape(-1, 4) for p in parts])
        s = np.concatenate([np.asarray(p[1], np.float64).reshape(-1) for p in parts])
        c = np.concatenate([np.asarray(p[2]).reshape(-1).astype(int) for p in parts])
        keep = _nms_min(b, s, 0.6)
        return b[keep], s[keep], c[keep]

    def close(self):
        self.det.close()


def _nms_min(b, s, thr):
    """점수 높은 순으로 남기고, 겹침(교집합 ÷ 작은 박스 넓이)이 thr 넘는 건 버림 → 조각·전체에서 같은 드론이 두 번 나온 것 정리"""
    order, keep = list(np.argsort(-s)), []
    area = (b[:, 2] - b[:, 0]).clip(0) * (b[:, 3] - b[:, 1]).clip(0)
    while order:
        i = order.pop(0)
        keep.append(i)
        rest = []
        for j in order:
            iw = min(b[i, 2], b[j, 2]) - max(b[i, 0], b[j, 0])
            ih = min(b[i, 3], b[j, 3]) - max(b[i, 1], b[j, 1])
            inter = max(iw, 0.0) * max(ih, 0.0)
            if inter / max(min(area[i], area[j]), 1e-6) <= thr:
                rest.append(j)
        order = rest
    return np.array(keep, dtype=int)


def drop_huge(boxes, scores, classes, frame_shape, max_frac):
    """화면 폭·높이의 max_frac보다 큰 박스는 버림. 모델이 점수 낮게 화면 전체를 박스로 내는 경우가 있는데
    (--conf 낮추면 통과됨), 경고 거리의 드론이 화면 절반을 덮을 일은 없음"""
    if not len(boxes) or max_frac >= 1.0:
        return boxes, scores, classes
    h, w = frame_shape[:2]
    keep = ((boxes[:, 2] - boxes[:, 0]) <= max_frac * w) & ((boxes[:, 3] - boxes[:, 1]) <= max_frac * h)
    return boxes[keep], scores[keep], classes[keep]


# 부저 핀이 다른 장치 핀과 겹치면 출력끼리 부딪혀 핀이 상할 수 있음 (BCM 번호, E22 배선은 루트 README 3-1)
E22_PINS = {14: "E22 RXD (UART TX)", 15: "E22 TXD (UART RX)", 17: "E22 AUX", 22: "E22 M0", 27: "E22 M1"}
LCD_PINS = {2: "LCD SDA (I2C)", 3: "LCD SCL (I2C)"}
HAT_PINS = {0: "HAT ID EEPROM", 1: "HAT ID EEPROM"}


def check_buzzer_pin(ap, pin, lcd=False, lora=False):
    """실행 전에 막기: --lcd면 I2C 핀, --lora면 E22 핀과 겹치면 에러. E22 핀은 --lora 없어도 경고"""
    if pin is None:
        return
    used = dict(HAT_PINS)
    if lcd:
        used.update(LCD_PINS)
    if lora:
        used.update(E22_PINS)
    if pin in used:
        ap.error(f"--buzzer-pin {pin}은 {used[pin]} 핀이라 못 씀 → 다른 핀으로 (예: --buzzer-pin 18)")
    if pin in E22_PINS:
        print(f"[주의] GPIO{pin}은 {E22_PINS[pin]} 자리. E22가 꽂혀 있으면 부저 출력과 부딪힘 → --buzzer-pin 18 권장")


def draw(frame, tracks, level, fps):
    for t in tracks:
        x1, y1, x2, y2 = map(int, t["box"])
        c = LEVEL_COLOR[t["level"]]
        cv2.rectangle(frame, (x1, y1), (x2, y2), c, 2)
        tag = f"#{t['id']} {t['conf']:.2f}" + (" APPROACH" if t["approaching"] else "")
        cv2.putText(frame, tag, (x1, max(15, y1 - 6)), cv2.FONT_HERSHEY_SIMPLEX, 0.5, c, 1)
    cv2.putText(frame, f"{LEVEL_NAME[level]}  {fps:.1f} fps", (10, 28),
                cv2.FONT_HERSHEY_SIMPLEX, 0.8, LEVEL_COLOR[level], 2)


# ---------------------------------------------------------------- 실행
if __name__ == "__main__":
    # 메인 루프는 modules/run.py로 옮김. 예전 명령도 그대로 되게 --mode mono로 넘겨줌
    sys.path.append(str(Path(__file__).resolve().parents[2] / "modules"))
    import run
    run.main(["--mode", "mono"] + sys.argv[1:])
