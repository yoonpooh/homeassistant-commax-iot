"""Commax IoT 통합 구성요소의 상수 정의"""

DOMAIN = "commax_iot"
NAME = "COMMAX IoT"
VERSION = "2026.12.18.1"

# API 엔드포인트
AUTH_URL = "https://gauth-v2.commaxcloud.net/v2/oauth/user/authorize"
GROUP_URL = "https://gauth-v2.commaxcloud.net/v2/group"
IOT_BASE_URL = "https://iot-v2.commaxcloud.net:443/v2"
DEVICE_LIST_URL = f"{IOT_BASE_URL}/resource/device/list"
COMMAND_URL = f"{IOT_BASE_URL}/command"

# 설정 키
CONF_MOBILE_UUID = "mobile_uuid"
CONF_USER_ID = "user_id"
CONF_USER_PASS = "user_pass"
CONF_RESOURCE_NO = "resource_no"
CONF_UPDATE_INTERVAL = "update_interval"
CONF_LOCAL_TRANSPORT = "local_transport"
CONF_LOCAL_HOST = "local_host"
CONF_LOCAL_PORT = "local_port"
CONF_LOCAL_MAP = "local_map"  # 클라우드 rootUuid -> 버스 번호
CONF_LOCAL_CONTROL = "local_control"  # 버스로 조명 제어. 기본 꺼짐
CONF_LOCAL_PROTECTED_ON = "local_protected_on"  # 버스로 켜지 않을 조명 번호 목록

# 월패드 RS485 로컬 연결 방식
LOCAL_TRANSPORT_NONE = "none"
LOCAL_TRANSPORT_TCP = "tcp"
DEFAULT_LOCAL_PORT = 8899  # EW11 기본 TCP 서버 포트

# 기본값
DEFAULT_UPDATE_INTERVAL = 30
DEFAULT_CLIENT_ID = "APP-IOS-com.commax.iphomeiot"
DEFAULT_CLIENT_SECRET = "Yb6SbSWIBMlV59F43eZo-a"
DEFAULT_OS_CODE = "IOS"
DEFAULT_GRANT_TYPE = "password"

# 디바이스 타입
DEVICE_TYPE_LIGHT = "light"
DEVICE_TYPE_BOILER = "boiler"
DEVICE_TYPE_SWITCH = "standbyPowerSwitch"
DEVICE_TYPE_FAN = "fanSystem"

# 서브 디바이스 타입
SUBDEVICE_SWITCH_BINARY = "switchBinary"
SUBDEVICE_ELECTRIC_METER = "electricMeter"
SUBDEVICE_AIR_TEMPERATURE = "airTemperature"
SUBDEVICE_THERMOSTAT_MODE = "thermostatMode"
SUBDEVICE_THERMOSTAT_SETPOINT = "thermostatSetpoint"
SUBDEVICE_FAN_MODE = "modeBinary"
SUBDEVICE_FAN_SPEED = "fanSpeed"

# 디바이스 값
DEVICE_OFF = "off"
DEVICE_ON = "on"

# 환기시스템 모드
FAN_DEFAULT_MODE = "auto"

# API 응답 코드
API_SUCCESS_CODE = "E0000"

# 토큰 만료 관련 설정 (초)
DEFAULT_TOKEN_EXPIRE = 259200  # 기본 만료 3일
TOKEN_EXPIRE_BUFFER = 60  # 만료 1분 전 재인증 시도

# 명령 반영 확인 (서버가 E0000으로 수락하고도 기기에 전달하지 않는 경우 대비)
COMMAND_VERIFY_DELAY = 5  # 전송 후 반영 여부를 확인하기까지 대기 (초)
COMMAND_RETRY_COUNT = 2  # 반영되지 않았을 때 재전송 횟수
COMMAND_LATE_RETRY_DELAY = 7  # 초
# 명령이 받아들여진 뒤 이 시간 동안은 엔티티가 "이미 그 값" 이라며 다음 명령을 건너뛸지 판단할 때
# 보이는 값 대신 그 명령 값을 쓴다 (초). 표시에는 쓰지 않는다.
COMMAND_SETTLE_SECONDS = 15
COMMAND_TIMEOUT = 10  # 클라우드 명령 응답을 기다리는 시간 (초). 넘으면 버스로 보낸다

# 서비스
SERVICE_CALL_ELEVATOR = "call_elevator"

# 플랫폼 목록
PLATFORMS = ["climate", "switch", "fan", "sensor"]
