import time
import config
import paho.mqtt.client as mqtt
import requests
import os
import json

last_state = None

def load_state():
    if os.path.exists(config.STATE_FILE):
        try:
            with open(config.STATE_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "power_220": None,
        "warn_low_sent": False,
        "crit_low_sent": False
    }

def save_state(state):
    with open(config.STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

def send_telegram_message(token, chat_ids, text, retries=3, delay=2):
    if not token or not str(token).strip():
        return

    # 2. Приводим chat_ids к списку, если передан один ID (строка или число)
    if isinstance(chat_ids, (int, str)):
        chat_ids = [chat_ids]
    if not chat_ids:
        return

    # Гарантируем правильный формат URL (с префиксом bot)
    clean_token = str(token).strip()
    if not clean_token.startswith("bot"):
        clean_token = f"bot{clean_token}"

    url = f"https://api.telegram.org/{clean_token}/sendMessage"

    # 3. Отправка по всем ID с повторными попытками
    for chat_id in chat_ids:
        payload = {"chat_id": chat_id, "text": text}

        for attempt in range(1, retries + 1):
            try:
                # Добавляем timeout, чтобы скрипт не завис при обрыве связи
                response = requests.post(url, data=payload, timeout=10)
                response.raise_for_status()
                break  # Успешно отправлено — прерываем цикл попыток для этого ID

            except requests.exceptions.RequestException as e:
                print(
                    f"Ошибка отправки для {chat_id} (попытка {attempt} из {retries}): {e}"
                )
                if attempt < retries:
                    time.sleep(delay)  # Пауза перед следующей попыткой
                else:
                    print(
                        f"Не удалось доставить сообщение для {chat_id} после {retries} попыток."
                    )

def on_connect(client, userdata, flags, reason_code):
    if reason_code == 0:
        print("Подключено к брокеру")
        client.subscribe(config.TOPICS)
    else:
        print(f"Ошибка подключения: {reason_code}")


def on_message(client, userdata, msg):
    global ups_state
    payload = msg.payload.decode("utf-8", errors="replace").strip()

    # 1. Обработка наличия сети 220 В
    if msg.topic == 'easypower/binary_sensor/power_220_in/state':
        current_state = payload
        last_state = ups_state.get("power_220")

        if last_state is not None and current_state != last_state:
            if current_state == "ON":
                msg_text = '✅✅✅ Зовнішнє живлення відновлено!'
                # При появлении сети сбрасываем флаги предупреждений о разряде
                ups_state["warn_low_sent"] = False
                ups_state["crit_low_sent"] = False
            else:
                msg_text = '⚠️‼️ Увага! Відключено зовнішнє живлення!'
            
            send_telegram_message(config.BOT_TOKEN, config.CHAT_ID, msg_text)

        if current_state != last_state:
            ups_state["power_220"] = current_state
            save_state(ups_state)

    # 2. Обработка метрик и контроль низкого заряда АКБ
    elif msg.topic == 'easypower/metrics':
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            print(f"Ошибка парсинга JSON: {payload}")
            return

        voltage = float(data.get("voltage", 0))
        current = float(data.get("current", 0)) # в мА (при разряде отрицательный)
        capacity = float(data.get("capacity", 0))
        max_cap = float(data.get("max_capacity", 26000)) # запасное значение 26000, если не передано в JSON

        # Считаем процент остатка
        pct = 0.0
        if max_cap > 0:
            pct = max(0.0, min(100.0, (capacity / max_cap) * 100.0))

        # Считаем примерный остаток времени (если идет разряд current < -50 мА)
        time_left_str = ""
        if current < -50 and capacity > 0:
            hours_left = capacity / (voltage * abs(current))
            h = int(hours_left)
            m = int((hours_left - h) * 60)
            time_left_str = f"\n⏳ Залишилось приблизно: ~{h} год {m:02d} хв"

        # Проверяем разряд ТОЛЬКО когда нет сети 220 В (или идет явный разряд current < -100 мА)
        is_discharging = (ups_state.get("power_220") == "OFF") or (current < -100)

        if is_discharging and voltage > 5.0:
            # Уровень 1: Предупреждение (заряд < 25% ИЛИ напряжение < 11.3 В)
            if (pct <= 25.0 or voltage <= 11.3) and not ups_state.get("warn_low_sent"):
                msg_text = (
                    f"🪫 Низький заряд АКБ!\n"
                    f"🔋 Заряд: {pct:.1f}% ({voltage:.2f} В){time_left_str}"
                )
                send_telegram_message(config.BOT_TOKEN, config.CHAT_ID, msg_text)
                ups_state["warn_low_sent"] = True
                save_state(ups_state)

            # Уровень 2: Критический разряд (заряд < 10% ИЛИ напряжение < 10.8 В)
            if (pct <= 10.0 or voltage <= 10.8) and not ups_state.get("crit_low_sent"):
                msg_text = (
                    f"🚨 КРИТИЧНИЙ розряд АКБ! Скоро відключення роутера!\n"
                    f"🔋 Заряд: {pct:.1f}% ({voltage:.2f} В){time_left_str}"
                )
                send_telegram_message(config.BOT_TOKEN, config.CHAT_ID, msg_text)
                ups_state["crit_low_sent"] = True
                save_state(ups_state)

        # Гистерезис сброса: если вдруг свет не вернулся, но АКБ подзарядился > 35% и > 12.0 В
        if pct > 35.0 and voltage > 12.0:
            if ups_state.get("warn_low_sent") or ups_state.get("crit_low_sent"):
                ups_state["warn_low_sent"] = False
                ups_state["crit_low_sent"] = False
                save_state(ups_state)

ups_state = load_state()

def main():
    client = mqtt.Client("mqtt-test2")
    client.on_connect = on_connect
    client.on_message = on_message
    client.username_pw_set(config.MQTTBroker["username"], config.MQTTBroker["password"])
    client.connect(config.MQTTBroker["broker"], config.MQTTBroker["port"], keepalive=60)
    client.loop_forever()

if __name__ == "__main__":
    main()
