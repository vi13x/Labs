# ЛР6 — разделение ответственности

Код программы находится в `Labs/OKS/Lab 6/lab6.py` (вариант 1, Fast Retransmit).
Разделение ниже используется только для отчёта: каждый описывает свою часть
изменений и вручную переписывает соответствующие фрагменты кода.

| Участник        | Зона ответственности |
|-----------------|---|
| Дима Лучезарный | `send_data` (TCP-ветка), `tcp_start_connection`, `tcp_process`, `tcp_process_segment`, `tcp_send_fin`, автоматическое закрытие, подсчёт символов после ACK в `tcp_handle_ack` |
| Настя           | `tcp_send_buffer`, `tcp_receive_buffer`, `tcp_queue_segment`, `tcp_accept_segment`, `tcp_drain_receive_buffer`, `tcp_unacked`, таймеры повторной передачи |
| Влад            | `apply_tcp_network_effects()` — потеря 10% и перепутывание 40%, задержка `TCP_NETWORK_HOLD_MS`, вызов непосредственно перед передачей в `transmit_next()` |
| Саша Зелень     | TCP-поля кадра, `TcpSegment`, `advance_sn`, `tcp_segment_from_body`, дублирующие ACK и Fast Retransmit |
| Саша Баяк       | Чекбоксы и их взаимоблокировка в `on_tcp_toggled`, `tcp_state_label`, `tcp_log_segment`, окно статуса с выводом `field=value` |

Общая база (ЛР3/ЛР4: формат кадра, FCS, стаффинг, COM-порты, старые буферы)
не переделывается и в зоны не входит.
