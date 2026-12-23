![Commax IoT Logo](images/logo.png)

# Commax IoT HomeAssistant 통합 구성요소

Commax IoT 시스템을 HomeAssistant에 연동하기 위한 Custom Integration입니다.

## 지원 디바이스

- **벽 스위치 (Switch)** - 조명, 실링팬 등 연결 부하 제어
- **보일러 (Thermostat)** - 온도 센서 및 온도 제어
- **콘센트 (Switch)** - 대기전력 차단 스위치
- **환기시스템 (Fan)** - 환기 모드 제어 (bypass/manual/auto)

## 설치 방법

### HACS를 통한 설치 (권장)

1. HACS > Integrations > Custom repositories
2. 저장소 URL 추가: `https://github.com/yoonpooh/homeassistant-commax-iot`
3. Category: Integration 선택
4. "ADD" 클릭 후 설치

### 수동 설치

1. 이 저장소를 다운로드하거나 클론
2. `custom_components/commax_iot` 폴더를 HomeAssistant의 `config/custom_components/` 디렉토리로 복사
3. HomeAssistant 재시작

## 설정

### HomeAssistant 통합 구성요소 추가

1. **설정 > 기기 및 서비스 > 통합 구성요소 추가**
2. "Commax IoT" 검색 및 선택
3. 다음 정보 입력:
   - **사용자 ID**: Commax 계정 아이디
   - **비밀번호**: Commax 계정 비밀번호
   - **업데이트 간격**: 상태 업데이트 주기 (기본값: 30초, 선택사항)

> **v1.0.7부터 간소화된 설정**: Client Secret, Mobile UUID, Resource No는 자동으로 처리되어 더 이상 입력할 필요가 없습니다.

## 사용법

### 벽 스위치 제어

```yaml
# 스위치 켜기
service: switch.turn_on
target:
  entity_id: switch.commax_living_room

# 스위치 끄기
service: switch.turn_off
target:
  entity_id: switch.commax_living_room
```

### 보일러 제어

```yaml
# 난방 켜기 및 온도 설정
service: climate.set_temperature
target:
  entity_id: climate.commax_thermostat
data:
  temperature: 22.5
  hvac_mode: heat

# 난방 끄기
service: climate.set_hvac_mode
target:
  entity_id: climate.commax_thermostat
data:
  hvac_mode: "off"
```

### 콘센트 제어

```yaml
# 콘센트 켜기
service: switch.turn_on
target:
  entity_id: switch.commax_outlet

# 콘센트 끄기
service: switch.turn_off
target:
  entity_id: switch.commax_outlet
```

### 환기시스템 제어

```yaml
# 환기시스템 모드 설정
service: fan.set_preset_mode
target:
  entity_id: fan.commax_ventilation
data:
  preset_mode: auto  # bypass, manual, auto 중 선택
```

### 엘리베이터 호출

월패드 RS485 로컬 연결과 버스 제어를 켜면 엘리베이터를 우리 집 층으로 부를 수 있습니다. CDP-1000Y 한 기종에서 확인했습니다.

```yaml
service: commax_iot.call_elevator
```

월패드가 접수하지 않으면 두 번까지 다시 보내고, 그래도 안 되면 오류를 냅니다.

## 월패드 RS485 로컬 연결 (선택)

코맥스 클라우드가 멈춰도 조명, 보일러, 환기 상태를 보고 제어하려면, 월패드 RS485 버스에 RS485-TCP 브리지(EW11 등)를 연결해 같이 쓸 수 있습니다. 확인한 월패드는 CDP-1000Y 한 기종입니다. 다른 기종은 연결 확인에서 해석할 수 없다고 나오면 지원하지 않는 것입니다.

1. 브리지 직렬 설정을 9600 8N1, TCP Server, Protocol None 으로 맞춥니다. EW11 기본 포트는 8899 입니다.
2. 통합 옵션 → **업데이트 간격과 로컬 연결**에서 연결 방식을 TCP 브리지로 고르고 IP, 포트를 넣습니다. 저장하면 약 10초 동안 버스를 듣고 응답한 기기를 보여줍니다.
3. 통합 옵션 → **기기와 버스 번호 잇기**에서 기기마다 버스 번호를 고릅니다. 기본 이름(전등05, 보일러02, 환기01)이면 번호를 미리 골라 둡니다. 목록에 지금 상태가 보이고, 벽 스위치나 월패드를 조작한 뒤 다시 보기를 하면 방금 바뀐 번호가 나옵니다.
4. 필요하면 **조명·보일러·환기를 버스로 제어 (실험적)** 을 켭니다. 버스로 켜면 안 되는 조명 번호는 켜기 금지 목록에 넣습니다.

동작 방식

- 번호를 이은 기기는 버스에서 15초 안에 받은 상태를 클라우드보다 먼저 씁니다. 클라우드가 죽어도 사용 가능으로 남습니다.
- 명령은 클라우드로 먼저 보냅니다. 클라우드가 명령을 거절하거나 10초 안에 답하지 않으면 같은 명령을 버스로 보냅니다.
- 클라우드가 받은 명령은 5초 뒤 반영됐는지 봅니다. 명령 뒤에 버스에서 그 기기 값을 받았으면 그 값으로, 아니면 클라우드 값으로 봅니다. 반영되지 않았거나 확인할 수 없으면 버스로 보내고, 반영되지 않았는데 버스도 실패하면 클라우드로 다시 보냅니다.
- 버스 명령은 하나씩, 월패드가 응답 없는 칸을 조회한 직후에 보냅니다. 빈 칸을 기다리느라 몇 초 걸릴 수 있고, 반영되지 않으면 세 번까지 다시 보냅니다.
- 명령 뒤 다른 기기가 바뀌면 오동작으로 보고 버스 제어를 스스로 끄고(옵션에도 저장) 알림을 띄웁니다. 그때 벽 스위치를 누른 경우에도 꺼질 수 있습니다.
- 보일러는 켜기·끄기·설정 온도, 환기는 켜기·끄기·풍량을 버스로 보냅니다. 환기 모드는 버스로 바꾸지 않고, 버스로 켜면 월패드에 수동으로 표시됩니다. 콘센트는 버스 형식을 확인한 뒤 추가합니다.
- 브리지 TCP 포트에는 보통 인증이 없어 같은 네트워크의 누구나 버스에 쓸 수 있습니다. 신뢰할 수 있는 네트워크에만 두세요.

설계는 [docs/local-rs485-design.md](docs/local-rs485-design.md) 에 있습니다.

## 문제 해결

### 인증 실패

- 사용자 ID/비밀번호가 정확한지 확인
- Commax 계정이 IoT 서비스에 등록되어 있는지 확인
- Commax IoT 앱에서 정상적으로 로그인되는지 확인

### 리소스를 찾을 수 없음

- Commax IoT 앱에서 월패드가 등록되어 있는지 확인
- 계정에 연결된 세대가 있는지 확인

### 디바이스가 표시되지 않음

- 해당 계정에 연결된 디바이스가 있는지 확인
- HomeAssistant 로그에서 오류 메시지 확인

### 제어가 작동하지 않음

- 네트워크 연결 상태 확인
- API 토큰 만료 여부 확인 (자동으로 갱신됨)
- 디바이스가 온라인 상태인지 확인

## 로그 확인

HomeAssistant 로그에서 디버그 정보 확인:

```yaml
logger:
  default: info
  logs:
    custom_components.commax_iot: debug
```

## 지원

- **이슈 리포트**: [GitHub Issues](https://github.com/yoonpooh/homeassistant-commax-iot/issues)
- **기능 요청**: [GitHub Issues](https://github.com/yoonpooh/homeassistant-commax-iot/issues)

## 라이선스

MIT License

## 주의사항

- 이 통합 구성요소는 비공식적이며 Commax에서 공식 지원하지 않습니다
- API 변경으로 인해 작동이 중단될 수 있습니다
- 개인적인 사용 목적으로만 사용하시기 바랍니다
- 너무 짧은 업데이트 간격은 API 제한에 걸릴 수 있습니다
