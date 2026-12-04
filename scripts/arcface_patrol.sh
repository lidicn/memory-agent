#!/bin/bash
# ArcFace 米家摄像头巡检（MA 维护，跑在 NAS 宿主；宿主机有 ffmpeg，MA 容器没有）
#
# 链路：go2rtc(RTSP 8554) 抓帧 -> ffmpeg 转 NV21 raw -> ArcFace /api/recognize_raw
#       -> 人脸结果 -> MA /api/vision/events/face（skip_vlm=true，只写 behavior_events，不烧 VLM）
#
# cron 示例（每 2 分钟一轮；按需调）：
#   */2 * * * * /vol1/1000/docker/memory-agent/scripts/arcface_patrol.sh >> /var/log/arcface_patrol.log 2>&1
#
# 边界：只读摄像头、只写 MA 的人脸观测；识别走本地 ArcFace（16ms/帧，不耗 LLM）。
set -u

ARCFACE="${ARCFACE_URL:-http://192.168.2.200:18080}"
MA="${MA_URL:-http://192.168.2.200:8086}"
CFG="${MA_CONFIG:-/vol1/1000/docker/memory-agent/data/config.json}"
GO2RTC_RTSP="${GO2RTC_RTSP:-rtsp://127.0.0.1:8554}"
W=640; H=480

# 设备令牌从 MA 配置读（运行时取，不落盘；⛔ 明文进任何文件/日志）
TOKEN=$(python3 -c "import json,sys;print(json.load(open(sys.argv[1])).get('vision_device_token',''))" "$CFG" 2>/dev/null)
if [ -z "$TOKEN" ]; then echo "$(date '+%F %T') 读不到 vision_device_token（$CFG），退出"; exit 1; fi

# 流 -> 房间（4 路；小黄人对应房间待出资人确认，暂用流名）
declare -A ROOM=(
  ["cam_客厅"]="客厅"
  ["cam_客厅标清"]="客厅"
  ["cam_书房"]="书房"
  ["cam_小黄人"]="小黄人"
)

for stream in "${!ROOM[@]}"; do
  room="${ROOM[$stream]}"
  f="/tmp/arcface_${stream}.nv21"
  if ! ffmpeg -y -rtsp_transport tcp -i "${GO2RTC_RTSP}/${stream}" -frames:v 1 \
        -vf "scale=${W}:${H}" -pix_fmt nv21 -f rawvideo "$f" >/dev/null 2>&1 || [ ! -s "$f" ]; then
    echo "$(date '+%F %T') $stream 抓帧失败"; continue
  fi
  resp=$(curl -s -m 12 -X POST --data-binary @"$f" \
         -H "Content-Type: application/octet-stream" \
         "$ARCFACE/api/recognize_raw?w=${W}&h=${H}")
  persons=$(printf '%s' "$resp" | python3 -c "
import sys, json
try: d = json.load(sys.stdin)
except Exception: d = {}
faces = [f for f in (d.get('faces') or []) if isinstance(f, dict) and f.get('name')]
print(json.dumps([{'name': f['name'], 'confidence': f.get('confidence'), 'via': 'arcface'} for f in faces], ensure_ascii=False))
")
  n=$(printf '%s' "$persons" | python3 -c "import sys,json;print(len(json.load(sys.stdin)))")
  body=$(python3 -c "import json,sys;print(json.dumps({'room':sys.argv[1],'persons':json.loads(sys.argv[2]),'trigger':'arcface_patrol','camera':sys.argv[3],'skip_vlm':True},ensure_ascii=False))" "$room" "$persons" "$stream")
  code=$(curl -s -o /dev/null -w '%{http_code}' -m 12 -X POST \
         -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
         -d "$body" "$MA/api/vision/events/face")
  echo "$(date '+%F %T') $stream room=$room faces=$n push=$code"
  rm -f "$f"
done
