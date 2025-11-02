import threading
import time
import os
import cv2
import RPi.GPIO as GPIO
import asyncio
import logging

from telegram import Update, Bot as SyncBot
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes


from dotenv import load_dotenv

# .env 파일에서 환경 변수를 읽어옴 (코드가 시작될 때)
load_dotenv()  


# 1) 텔레그램 봇 설정 (동기용 SyncBot 객체 전역 생성)

TOKEN = os.getenv("TELEGRAM_TOKEN")  
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")  

# 토큰이 없을 경우 프로그램을 종료하는 방어 코드
if TOKEN is None or CHAT_ID is None:
    logging.error("환경 변수(TELEGRAM_TOKEN, TELEGRAM_CHAT_ID)가 설정되지 않았습니다.")
    print("환경 변수가 설정되지 않았습니다. .env 파일을 확인하세요.")
    exit()

sync_bot = SyncBot(token=TOKEN)


# 2) 로그 설정

logging.basicConfig(
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    level=logging.INFO
)


# 3) GPIO 및 상수 설정

GPIO.setmode(GPIO.BCM)   # BCM 모드
GPIO.setwarnings(False)  # 경고 메시지 비활성화

TRIG_PIN = 20   # HC-SR04 TRIG → BCM20
ECHO_PIN = 16   # HC-SR04 ECHO → BCM16
LED_PIN = 6   # LED → BCM6 

# 핀 모드 설정
GPIO.setup(TRIG_PIN, GPIO.OUT)  # TRIG 핀을 출력으로 설정
GPIO.setup(ECHO_PIN, GPIO.IN)  # ECHO 핀을 입력으로 설정
GPIO.setup(LED_PIN, GPIO.OUT)  # LED 핀을 출력으로 설정

# 동작 임계값 설정
THRESHOLD_DISTANCE = 30.0   # cm: 기준 거리
ALERT_INTERVAL = 20.0    # 초: 재알림 최소 간격

# 사진 저장 디렉터리리
IMAGE_DIR = "/tmp"
IMAGE_NAME = "capture"  # 실제 파일명: /tmp/capture_<timestamp>.jpg

latest_distance = None  # 마지막으로 측정된 거리
monitoring_enabled = False  # 플래그가 True 되어야 거리 측정, 경고 시작 (/start 명령 활성화 여부)
is_too_close = False  # 기준 거리 이내 상태 플래그
last_alert_time = 0.0  # 마지막 알림 시각


# 4) 초음파 거리 측정 함수

def measureDistance(trig: int, echo: int, timeout: float = 0.05):
    '''
    초음파 펄스를 보내고 에코 시간을 측정하여 거리 계산
    타임아웃 시 None 반환
    '''
    time.sleep(0.3)   # 센서 안정화 대기
    GPIO.output(trig, GPIO.HIGH)
    time.sleep(0.00001)   # 센서 권장 펄스 폭 (10μs)
    GPIO.output(trig, GPIO.LOW)

    # 에코 시작 신호 대기
    start_wait = time.time()
    while GPIO.input(echo) == 0:
        if time.time() - start_wait > timeout:
            logging.warning("ECHO 신호 미수신 시작 타임아웃")
            return None
    pulse_start = time.time()

    # 에코 종료 신호 대기
    start_wait = time.time()
    while GPIO.input(echo) == 1:
        if time.time() - start_wait > timeout:
            logging.warning("ECHO 신호 미수신 종료 타임아웃")
            return None
    pulse_end = time.time()

    # 시간 차로 거리 계산
    pulse_duration = pulse_end - pulse_start
    distance_cm = pulse_duration * 343 * 100 / 2
    return round(distance_cm, 2)


# 5) USB 카메라 사진 캡처 함수

def capture_photo():
    '''
    USB 카메라에서 한 프레임 캡처 후 로컬에 저장하고 파일 경로 반환
    실패 시 빈 문자열 반환
    '''
    cap = cv2.VideoCapture(0)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)

    if not cap.isOpened():
        logging.error("USB 카메라를 열 수 없습니다.")
        return ""

    ret, frame = cap.read()
    cap.release()
    if not ret:
        logging.error("카메라에서 프레임을 읽을 수 없습니다.")
        return ""

    # 파일명에 타임스탬프 추가
    timestamp = int(time.time())
    filename = f"{IMAGE_NAME}_{timestamp}.jpg"
    path = os.path.join(IMAGE_DIR, filename)
    cv2.imwrite(path, frame)
    return path


# 6) 텔레그램 메시지/사진 동기 전송 함수

def send_message_sync(text):
    '''
    asyncio.run으로 Bot.send_message 코루틴 실행
    '''
    try:
        asyncio.run(sync_bot.send_message(chat_id=CHAT_ID, text=text))
    except Exception as e:
        logging.error(f"텔레그램 메시지 전송 오류: {e}")

def send_photo_sync(path):
    '''
    저장된 JPEG 파일(path)을 텔레그램으로 전송한 뒤 로컬에서 삭제
    asyncio.run으로 Bot.send_photo 코루틴 실행
    '''
    if not path or not os.path.exists(path):
        return

    try:
        asyncio.run(sync_bot.send_photo(chat_id=CHAT_ID, photo=open(path, 'rb')))
    except Exception as e:
        logging.error(f"텔레그램 사진 전송 오류: {e}")
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


# 7) /start 핸들러 (비동기)

async def start_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    '''
    모니터링을 시작하고 안내 메시지를 보냄
    '''
    global monitoring_enabled
    if not monitoring_enabled:
        monitoring_enabled = True
        await update.message.reply_text(
            "모니터링을 시작합니다! 화면과의 거리 측정을 활성화했습니다.\n"
            "이제 30cm 이하로 가까워지면 자동으로 사진을 찍어 전송합니다.\n"
            "/status 를 입력하면 최신 거리를 알려드립니다.\n"
            "/stop 을 입력하면 측정을 일시 중지할 수 있습니다."
        )
    else:
        await update.message.reply_text("이미 모니터링이 활성화된 상태입니다.")


# 8) /status 핸들러 (비동기)

async def status_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    '''
    최근 측정된 거리를 사용자에게 알려줌
    '''
    global latest_distance
    if latest_distance is None:
        await update.message.reply_text("아직 거리를 측정하지 못했습니다. 잠시 후 다시 시도해주세요.")
    else:
        await update.message.reply_text(f"현재 화면과의 최신 거리는 약 {latest_distance:.1f}cm 입니다.")


# 9) /stop 핸들러 (비동기)

async def stop_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    '''
    모니터링 중지
    '''
    global monitoring_enabled
    if monitoring_enabled:
        monitoring_enabled = False
        await update.message.reply_text("모니터링을 중지했습니다. 더 이상 거리 측정이나 사진 전송이 이루어지지 않습니다.")
    else:
        await update.message.reply_text("이미 모니터링이 중지된 상태입니다.")


# 10) 센서 모니터링 루프 (동기, 별도 스레드)

def sensor_monitoring_loop():
    '''
    주기적으로 거리 측정, 임계값 이하 시 LED 점멸 및 알림/사진 전송
    '''
    global is_too_close, last_alert_time, latest_distance, monitoring_enabled

    while True:
        if not monitoring_enabled:
            # /start 전에는 아무 동작도 하지 않고 잠시 대기
            time.sleep(0.5)
            continue
        
        # 거리 측정
        dist = measureDistance(TRIG_PIN, ECHO_PIN)
        if dist is None:
            latest_distance = None
            
            # LED가 켜져 있으면 끄기
            GPIO.output(LED_PIN, GPIO.LOW)
            time.sleep(0.5)
            continue

        latest_distance = dist
        now = time.time()

        # 30cm 이하인 경우
        if dist <= THRESHOLD_DISTANCE:
            # LED 깜빡이기 (한 번 깜빡)
            GPIO.output(LED_PIN, GPIO.HIGH)
            time.sleep(1.0)
            GPIO.output(LED_PIN, GPIO.LOW)

            # 첫 경고 알림, 재알림 간격 확인
            if not is_too_close:
                is_too_close = True
                last_alert_time = now

                text = f"화면과 거리를 두고 사용하세요! (현재 거리: {dist:.1f}cm)"
                send_message_sync(text)

                # 사진 캡처 후 텔레그램으로 전송
                img_path = capture_photo()
                if img_path:
                    send_photo_sync(img_path)
            else:
                if now - last_alert_time >= ALERT_INTERVAL:   # 20초가 지났을 경우 재알림
                    last_alert_time = now
                    msg = f"여전히 화면과 거리가 가까워요! (현재 거리: {dist:.1f}cm)"
                    send_message_sync(msg)

        # 30cm보다 멀어졌을 때
        else:
            if is_too_close:
                is_too_close = False 
            # LED 끄기
            GPIO.output(LED_PIN, GPIO.LOW)

        time.sleep(0.5)


# 11) main() 함수: 핸들러 등록, 센서 스레드 실행 + GPIO cleanup

def main():
    # 1) 텔레그램 핸들러 등록
    app = ApplicationBuilder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start_handler))
    app.add_handler(CommandHandler("status", status_handler))
    app.add_handler(CommandHandler("stop", stop_handler))

    # 2) 센서 감시 루프를 별도 데몬 스레드로 실행
    sensor_thread = threading.Thread(target=sensor_monitoring_loop, daemon=True)
    sensor_thread.start()

    # 3) 봇을 실행하고 Ctrl+C로 안전하게 종료 처리
    try:
        app.run_polling(drop_pending_updates=True)
    except KeyboardInterrupt:
        logging.info("KeyboardInterrupt 감지: 프로그램을 종료합니다.")
    finally:
        # 프로그램이 종료될 때 GPIO를 항상 정리
        GPIO.cleanup()
        logging.info("GPIO cleanup 완료")

if __name__ == '__main__':
    main()
