# ЛР6, вариант 1 (Fast Retransmit).
# Программа построена на базе ЛР4: топология, параметры COM-портов,
# формат кадра, циклический код, стаффинг и старый приём сохранены.
# разделение ответственности намеренно не выполняется: весь код в одном файле.

import sys
import random
import codecs
from collections import deque
from dataclasses import dataclass
from math import ceil

import serial
import serial.tools.list_ports

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QGridLayout, QVBoxLayout,
    QHBoxLayout, QLabel, QComboBox, QTextEdit,
    QMessageBox, QGroupBox, QCheckBox
)
from PyQt6.QtCore import QThread, QTimer, pyqtSignal, Qt
from PyQt6.QtGui import QTextCursor


# ============================================================
# ПАРАМЕТРЫ КАДРА — СОХРАНЕНЫ ИЗ ЛР3
# ============================================================

FRAME_FLAG = b"450502-1"
FLAG_SIZE = len(FRAME_FLAG)
MAX_FRAME_SIZE = 100
SERVICE_FIELD_SIZE = 1

FCS_BITS = 10
FCS_SIZE = 2
RESERVED_SIZE = 8

MAX_DATA_SIZE = (
    MAX_FRAME_SIZE
    - FLAG_SIZE
    - 3 * SERVICE_FIELD_SIZE
    - FCS_SIZE
    - RESERVED_SIZE
)

BODY_SIZE = MAX_FRAME_SIZE - FLAG_SIZE
BODY_BITS = BODY_SIZE * 8
MAX_STUFFED_BODY_SIZE = 2 * BODY_SIZE  # Не более одного вставленного бита на бит тела.

# Вероятности первого варианта применяются при прослушивании и попытке передачи байта.
CHANNEL_BUSY_PROBABILITY = 0.10
BYTE_COLLISION_PROBABILITY = 0.40
MAX_BYTE_ATTEMPTS = 16
BACKOFF_EXPONENT_LIMIT = 10
MIN_SLOT_MS = 10
UART_BITS_PER_BYTE = 10  # 8N1: стартовый бит, 8 бит данных, стоповый бит.

# Стаффинг исключает флаг из тела кадра. За настоящим флагом следует
# нулевой тип кадра, поэтому флаг с 0xff однозначно обозначает Jam-сигнал.
JAM_SIGNAL = FRAME_FLAG + b'\xff'

# Порядок полей в передаваемом теле кадра (как в ЛР3):
# тип, номер, контрольная сумма, данные, FCS, резерв.
TYPE_OFFSET = 0
NUMBER_OFFSET = 1
CHECKSUM_OFFSET = 2
DATA_OFFSET = 3
DATA_END = DATA_OFFSET + MAX_DATA_SIZE
FCS_OFFSET = DATA_END
RESERVED_OFFSET = FCS_OFFSET + FCS_SIZE

GENERATOR_POLY = 0b10000001001
CODEWORD_BITS = MAX_DATA_SIZE * 8 + FCS_BITS

# ============================================================
# TCP-ПОЛЯ ЛР6 — ИСПОЛЬЗУЕМ ЧАСТЬ ЗАРЕЗЕРВИРОВАННЫХ БАЙТОВ КАДРА
# ============================================================

TCP_SN_OFFSET = RESERVED_OFFSET
TCP_AN_OFFSET = RESERVED_OFFSET + 1
TCP_FLAGS_OFFSET = RESERVED_OFFSET + 2
TCP_LENGTH_OFFSET = RESERVED_OFFSET + 3

TCP_FLAG_SYN = 0b00000001
TCP_FLAG_ACK = 0b00000010
TCP_FLAG_FIN = 0b00000100

# Поля SN и AN занимают по одному байту, поэтому номера байтов
# сообщения циклические с периодом 256 (переполнение по модулю 256).
TCP_SEQUENCE_MODULO = 256
# MSS меньше 79: короткий сегмент дополняется нулями до фиксированного
# кадра, а длина полезной нагрузки хранится в отдельном байте.
TCP_MSS = 32
# Вероятности варианта 1: потеря одного случайного сегмента 10%,
# перепутывание двух случайных сегментов 40%.
TCP_LOSS_PROBABILITY = 0.10
TCP_REORDER_PROBABILITY = 0.40
# Небольшая задержка в эмуляции СПД: пока кадры ждут передачи,
# в очереди может оказаться несколько сегментов, и перепутывание
# действительно видно. Вставка производится непосредственно перед передачей.
TCP_NETWORK_HOLD_MS = 60
TCP_RETRY_TIMEOUT_MS = 700
TCP_MAX_RETRIES = 12
TCP_TIME_WAIT_MS = 1000
TCP_DUP_ACK_THRESHOLD = 3  # Fast Retransmit: упрощённо, без расчёта RTO по формуле.


def bytes_to_bits(data: bytes) -> str:
    return ''.join(f'{byte:08b}' for byte in data)


FLAG_BITS = bytes_to_bits(FRAME_FLAG)
FLAG_MASK = FLAG_BITS[:-1]
MASK_SIZE = len(FLAG_MASK)


def bits_to_bytes(bits: str) -> bytes:
    if len(bits) % 8:
        bits += '0' * (8 - len(bits) % 8)
    return bytes(
        int(bits[i:i + 8], 2)
        for i in range(0, len(bits), 8)
    )


# ============================================================
# ЦИКЛИЧЕСКИЙ КОД И ИСПРАВЛЕНИЕ ОШИБОК — БАЗА ЛР3
# ============================================================

def polynomial_remainder(value: int, divisor: int) -> int:
    divisor_degree = divisor.bit_length() - 1
    while value and value.bit_length() - 1 >= divisor_degree:
        shift = value.bit_length() - 1 - divisor_degree
        value ^= divisor << shift
    return value


def calculate_fcs(data: bytes) -> int:
    if len(data) != MAX_DATA_SIZE:
        raise ValueError('FCS calculation requires exactly 79 data bytes.')
    data_value = int(bytes_to_bits(data), 2)
    return polynomial_remainder(data_value << FCS_BITS, GENERATOR_POLY)


def fcs_to_bytes(fcs_value: int) -> bytes:
    bits = f'{fcs_value:010b}' + '000000'
    return bits_to_bytes(bits)


def fcs_from_bytes(fcs_bytes: bytes) -> int:
    return int(bytes_to_bits(fcs_bytes)[:FCS_BITS], 2)


def syndrome_for_codeword(data: bytes, fcs_value: int) -> int:
    value = (int(bytes_to_bits(data), 2) << FCS_BITS) | fcs_value
    return polynomial_remainder(value, GENERATOR_POLY)


def find_single_bit_position(syndrome: int):
    """Поиск одиночной ошибки вычислением остатков, без таблицы."""
    found_position = None
    for position in range(CODEWORD_BITS):
        # Позиции считаются слева, степени полинома — справа.
        exponent = CODEWORD_BITS - 1 - position
        # Ошибка в одном бите соответствует полиному x**exponent.
        # Делим его на G(x) по модулю 2, как при ручном расчёте.
        error_syndrome = polynomial_remainder(
            1 << exponent, GENERATOR_POLY
        )
        if error_syndrome == syndrome:
            if found_position is not None:
                # Несколько подходящих позиций: однозначного решения нет.
                return None
            found_position = position
    return found_position


def correct_single_bit_error(data: bytes, fcs_value: int):
    if len(data) != MAX_DATA_SIZE or not 0 <= fcs_value < (1 << FCS_BITS):
        raise ValueError('Invalid data length or FCS value.')

    # Синдром: остаток от деления принятого слова Data + FCS на G(x).
    syndrome = syndrome_for_codeword(data, fcs_value)
    if syndrome == 0:
        return data, fcs_value, None, True

    # Вычисляем остатки для возможных позиций прямо при приёме.
    position = find_single_bit_position(syndrome)
    if position is None:
        return data, fcs_value, None, False

    data_bits = list(bytes_to_bits(data))
    fcs_bits = list(f'{fcs_value:010b}')
    corrected_data = data
    corrected_fcs = fcs_value

    if position < len(data_bits):
        data_bits[position] = '1' if data_bits[position] == '0' else '0'
        corrected_data = bits_to_bytes(''.join(data_bits))
        correction = ('data', position)
    else:
        fcs_position = position - len(data_bits)
        fcs_bits[fcs_position] = '1' if fcs_bits[fcs_position] == '0' else '0'
        corrected_fcs = int(''.join(fcs_bits), 2)
        correction = ('fcs', fcs_position)

    # Проверяем исправленное слово повторным делением.
    valid = syndrome_for_codeword(corrected_data, corrected_fcs) == 0
    if not valid:
        return data, fcs_value, None, False
    return corrected_data, corrected_fcs, correction, True


# ============================================================
# ФОРМИРОВАНИЕ КАДРА — БАЗА ЛР3 + TCP-ПОЛЯ ЛР6
# ============================================================

class Frame:
    def __init__(
        self,
        data: bytes,
        sn: int = 0,
        an: int = 0,
        flags: int = 0,
        data_length: int | None = None
    ):
        if len(data) > MAX_DATA_SIZE:
            raise ValueError('The data field exceeds the allowed size of 79 bytes.')
        if not all(0 <= value < TCP_SEQUENCE_MODULO for value in (sn, an, flags)):
            raise ValueError('TCP header fields must fit in one byte.')

        actual_length = len(data) if data_length is None else data_length
        if not 0 <= actual_length <= len(data):
            raise ValueError('Invalid TCP data length.')

        # Фиксированный размер кадра сохраняем: короткий сегмент
        # автодополняется нулями, настоящая длина лежит в data_length.
        self.data = data.ljust(MAX_DATA_SIZE, b'\x00')
        self.frame_type = 0
        self.frame_number = 0
        self.checksum = 0
        self.fcs_value = calculate_fcs(self.data)
        self.fcs_bytes = fcs_to_bytes(self.fcs_value)
        self.sn = sn
        self.an = an
        self.flags = flags
        self.data_length = actual_length
        self.reserved = bytes([sn, an, flags, actual_length]) + bytes(
            RESERVED_SIZE - 4
        )

    def body_bytes(self) -> bytes:
        body = (
            bytes([self.frame_type, self.frame_number, self.checksum])
            + self.data
            + self.fcs_bytes
            + self.reserved
        )
        if len(body) != BODY_SIZE:
            raise ValueError(f'Incorrect body length: {len(body)} instead of {BODY_SIZE}.')
        return body

    def to_bytes(self) -> bytes:
        frame = FRAME_FLAG + self.body_bytes()
        if len(frame) != MAX_FRAME_SIZE:
            raise ValueError('The frame must be exactly 100 bytes before stuffing.')
        return frame


# ============================================================
# TCP-СЕГМЕНТ И ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ЛР6
# ============================================================

@dataclass(frozen=True)
class TcpSegment:
    sn: int
    an: int
    flags: int
    payload: bytes = b''

    @property
    def syn(self):
        return bool(self.flags & TCP_FLAG_SYN)

    @property
    def ack(self):
        return bool(self.flags & TCP_FLAG_ACK)

    @property
    def fin(self):
        return bool(self.flags & TCP_FLAG_FIN)


def advance_sn(number: int, byte_count: int) -> int:
    # Нумеруются байты сообщения, а не сегменты. Период — 256.
    return (number + byte_count) % TCP_SEQUENCE_MODULO


def tcp_segment_from_body(body: bytes) -> TcpSegment:
    if len(body) != BODY_SIZE:
        raise ValueError('Received body has an incorrect length.')

    data_length = body[TCP_LENGTH_OFFSET]
    if data_length > MAX_DATA_SIZE:
        raise ValueError('TCP data length exceeds the data field.')

    return TcpSegment(
        sn=body[TCP_SN_OFFSET],
        an=body[TCP_AN_OFFSET],
        flags=body[TCP_FLAGS_OFFSET],
        payload=body[DATA_OFFSET:DATA_OFFSET + data_length]
    )


def seq_distance(from_number: int, to_number: int) -> int:
    # Расстояние по кольцу номеров байтов, 0..255.
    return (to_number - from_number) % TCP_SEQUENCE_MODULO


# ============================================================
# БИТОВЫЙ СТАФФИНГ И СНЯТИЕ СТАФФИНГА — БАЗА ЛР3
# ============================================================

def bit_stuff_with_map(bits: str):
    result = []
    logical_to_raw = []
    tail = ''
    for bit in bits:
        logical_to_raw.append(len(result))
        result.append(bit)
        tail = (tail + bit)[-MASK_SIZE:]
        if tail == FLAG_MASK:
            result.append('0')
            tail = (tail + '0')[-MASK_SIZE:]
    return ''.join(result), logical_to_raw


def destuff_body(raw_bits: str):
    output = []
    tail = ''
    expect_stuffed_zero = False
    consumed = 0
    for bit in raw_bits:
        consumed += 1
        if expect_stuffed_zero:
            if bit != '0':
                raise ValueError('Invalid bit stuffing: expected an inserted zero.')
            tail = (tail + bit)[-MASK_SIZE:]
            expect_stuffed_zero = False
            if len(output) == BODY_BITS:
                break
            continue
        output.append(bit)
        tail = (tail + bit)[-MASK_SIZE:]
        if tail == FLAG_MASK:
            expect_stuffed_zero = True
        if len(output) == BODY_BITS and not expect_stuffed_zero:
            break
    if len(output) != BODY_BITS or expect_stuffed_zero:
        return None, 0
    return ''.join(output), consumed


def safe_data_error_positions(stuffed_bits: str, logical_to_raw):
    mask_value = int(FLAG_MASK, 2)
    unsafe_raw = set()
    for start in range(max(0, len(stuffed_bits) - MASK_SIZE + 1)):
        window = stuffed_bits[start:start + MASK_SIZE]
        if len(window) != MASK_SIZE:
            continue
        if (int(window, 2) ^ mask_value).bit_count() <= 1:
            unsafe_raw.update(range(start, start + MASK_SIZE))
    safe_by_byte = {}
    for bit_in_field in range(MAX_DATA_SIZE * 8):
        logical_position = DATA_OFFSET * 8 + bit_in_field
        raw_position = logical_to_raw[logical_position]
        if raw_position not in unsafe_raw:
            byte_index = bit_in_field // 8
            safe_by_byte.setdefault(byte_index, []).append(
                (logical_position, raw_position)
            )
    if not safe_by_byte:
        return [
            (DATA_OFFSET * 8 + i, logical_to_raw[DATA_OFFSET * 8 + i])
            for i in range(MAX_DATA_SIZE * 8)
        ]
    chosen_byte = random.choice(list(safe_by_byte.keys()))
    return safe_by_byte[chosen_byte]


# ============================================================
# ВСПОМОГАТЕЛЬНОЕ ФОРМАТИРОВАНИЕ — БАЗА ЛР3
# ============================================================

def bits_html(bits: str, underlined_positions=None, group_bytes=True) -> str:
    underlined_positions = set(underlined_positions or [])
    tokens = []
    for i, bit in enumerate(bits):
        if i in underlined_positions:
            tokens.append(f'<u>{bit}</u>')
        else:
            tokens.append(bit)
    if group_bytes:
        groups = [''.join(tokens[i:i + 8]) for i in range(0, len(tokens), 8)]
        return ','.join(groups)
    return ''.join(tokens)


# ============================================================
# ПОТОК ЧТЕНИЯ COM-ПОРТА — БАЗА ЛР3
# ============================================================

class SerialReaderThread(QThread):
    data_received = pyqtSignal(bytes)
    error_occurred = pyqtSignal(str)

    def __init__(self, serial_port):
        super().__init__()
        self.serial_port = serial_port
        self.running = True

    def run(self):
        while self.running:
            try:
                if not self.serial_port or not self.serial_port.is_open:
                    self.msleep(30)
                    continue
                # Ожидаем первый байт не дольше timeout, затем считываем
                # доступную порцию. Границы чтений не являются границами кадра.
                chunk = self.serial_port.read(self.serial_port.in_waiting or 1)
                if chunk:
                    self.data_received.emit(chunk)
            except Exception as exc:
                if self.running:
                    self.error_occurred.emit(f'Ошибка чтения COM-порта: {exc}')
                self.msleep(250)

    def stop(self):
        self.running = False
        self.wait(1500)


# ============================================================
# ПОЛЕ ВВОДА ТЕКСТА — БАЗА ЛР3
# ============================================================

class CharTextEdit(QTextEdit):
    char_pressed = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.cursorPositionChanged.connect(self._lock_cursor_to_end)

    def _lock_cursor_to_end(self):
        cursor = self.textCursor()
        if not cursor.atEnd():
            cursor.movePosition(QTextCursor.MoveOperation.End)
            self.setTextCursor(cursor)

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        self.moveCursor(QTextCursor.MoveOperation.End)

    def mouseDoubleClickEvent(self, event):
        self.moveCursor(QTextCursor.MoveOperation.End)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
            event.accept()
            return
        if event.key() in (
            Qt.Key.Key_Left, Qt.Key.Key_Up,
            Qt.Key.Key_Home, Qt.Key.Key_PageUp
        ):
            self.moveCursor(QTextCursor.MoveOperation.End)
            event.accept()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.char_pressed.emit('\n')
            super().keyPressEvent(event)
            self.moveCursor(QTextCursor.MoveOperation.End)
            return
        if event.text() and event.text().isprintable():
            self.char_pressed.emit(event.text())
        super().keyPressEvent(event)
        self.moveCursor(QTextCursor.MoveOperation.End)


# ============================================================
# ОСНОВНОЕ ПРИЛОЖЕНИЕ
# ============================================================

class ComPortApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self.serial = serial.Serial()
        self.reader_thread = None

        self.tx_buffer = bytearray()
        self.tx_count = 0
        self.tx_queue = deque()
        self.tx_wire = b''
        self.tx_byte_index = 0
        self.tx_byte_attempts = 0
        self.tx_phase = 'listen'
        self.tx_frame_chars = 0
        self.tx_collisions = 0
        self.tx_frame_html = ''
        # Одна последовательность попыток в основном цикле Qt. Таймер
        # освобождает интерфейс на время прослушивания и случайной задержки.
        self.tx_timer = QTimer(self)
        self.tx_timer.setSingleShot(True)
        self.tx_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.tx_timer.timeout.connect(self.transmit_next)

        self.rx_buffer = bytearray()
        self.receiving_frame = False
        self.rx_wire = bytearray()
        self.rx_byte_collisions = 0
        self.rx_error_reported = False

        self.rx_decoder = codecs.getincrementaldecoder('utf-8')(errors='replace')

        # ========================================================
        # TCP ЛР6. Новая буферизация: до формирования кадров (передача)
        # и после разбора кадров (приём). Старые буферы ЛР3/ЛР4 не трогаем.
        # ========================================================
        self.tcp_send_buffer = bytearray()
        self.tcp_receive_buffer = {}
        self.tcp_state = 'CLOSED'
        self.tcp_iss = 0
        self.tcp_irs = 0
        self.tcp_snd_nxt = 0
        self.tcp_snd_una = 0
        self.tcp_rcv_nxt = 0
        # sn -> {'segment', 'attempts', 'consumed', 'is_data', 'chars'}
        self.tcp_unacked = {}
        self.tcp_dup_acks = 0
        self.tcp_fast_retransmitted = set()
        self.tcp_close_after_flush = False

        # Таймер повторной передачи и задержка эмуляции СПД перед передачей.
        self.tcp_retry_timer = QTimer(self)
        self.tcp_retry_timer.setSingleShot(True)
        self.tcp_retry_timer.timeout.connect(self.tcp_on_retry_timeout)
        self.tcp_hold_timer = QTimer(self)
        self.tcp_hold_timer.setSingleShot(True)
        self.tcp_hold_timer.timeout.connect(self.transmit_next)
        self.tcp_timewait_timer = QTimer(self)
        self.tcp_timewait_timer.setSingleShot(True)
        self.tcp_timewait_timer.timeout.connect(self.tcp_on_timewait_timeout)

        self.init_ui()

    def init_ui(self):
        self.setWindowTitle("COM-порт Мессенджер_1")
        self.resize(560, 480)
        self.setStyleSheet("QWidget { font-size: 14px; }")

        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        layout = QVBoxLayout(central_widget)

        control_group = QGroupBox("Окно управления")
        ctrl_layout = QVBoxLayout()
        port_layout = QHBoxLayout()
        check_layout = QHBoxLayout()

        self.port_combo = QComboBox()
        self.port_combo.setEditable(False)
        self.update_ports()
        self.port_combo.currentTextChanged.connect(self.try_open_port)

        self.baudrate_combo = QComboBox()
        self.baudrate_combo.addItems([
            "110", "300", "600", "1200", "2400", "4800", "9600",
            "14400", "19200", "38400", "57600", "115200"
        ])
        self.baudrate_combo.setCurrentText("9600")
        self.baudrate_combo.currentTextChanged.connect(self.update_baudrate)

        port_layout.addWidget(QLabel("COM-порт:"))
        port_layout.addWidget(self.port_combo)
        port_layout.addWidget(QLabel("Скорость:"))
        port_layout.addWidget(self.baudrate_combo)

        # Как в ЛР4: эмуляция ошибок в той же строке, CSMA/CD — сверху справа.
        self.error_checkbox = QCheckBox("Эмуляция ошибок (10%)")
        self.error_checkbox.setChecked(False)
        port_layout.addWidget(self.error_checkbox)

        self.csma_checkbox = QCheckBox("CSMA/CD")
        self.csma_checkbox.setToolTip("Эмуляция доступа к моноканалу")

        # Новые переключатели ЛР6 добавляются в ту же группу отдельной строкой.
        self.tcp_checkbox = QCheckBox("TCP (Fast Retransmit)")
        self.tcp_checkbox.setToolTip("Включение алгоритма TCP")
        self.tcp_checkbox.toggled.connect(self.on_tcp_toggled)
        self.tcp_nondet_checkbox = QCheckBox("Недетерминированность СПД")
        self.tcp_nondet_checkbox.setToolTip(
            "Потеря одного случайного сегмента 10%, "
            "перепутывание двух случайных сегментов 40%"
        )
        self.tcp_nondet_checkbox.setEnabled(False)

        check_layout.addWidget(self.tcp_checkbox)
        check_layout.addWidget(self.tcp_nondet_checkbox)
        ctrl_layout.addLayout(port_layout)
        ctrl_layout.addLayout(check_layout)
        control_group.setLayout(ctrl_layout)

        # Переключатель занимает свободное место справа в заголовке группы,
        # как в ЛР4. Размеры окон ввода и вывода не меняются.
        control_area = QWidget()
        control_layout = QGridLayout(control_area)
        control_layout.setContentsMargins(0, 0, 0, 0)
        control_layout.addWidget(control_group, 0, 0)
        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(0, 0, 10, 0)
        header_layout.addStretch()
        header_layout.addWidget(self.csma_checkbox, alignment=Qt.AlignmentFlag.AlignTop)
        control_layout.addLayout(header_layout, 0, 0)
        layout.addWidget(control_area)

        layout.addWidget(QLabel("Окно ввода:"))
        self.input_field = CharTextEdit()
        # Минимальная высота и компоновка сохранены из ЛР3.
        self.input_field.setMinimumHeight(100)
        self.input_field.char_pressed.connect(self.send_data)
        layout.addWidget(self.input_field)

        layout.addWidget(QLabel("Окно вывода:"))
        self.output_field = QTextEdit()
        self.output_field.setReadOnly(True)
        layout.addWidget(self.output_field)

        status_group = QGroupBox("Окно статуса")
        status_layout = QVBoxLayout()

        self.status_label = QLabel("Передано символов: 0")
        self.status_label.setStyleSheet("font-weight: bold;")
        status_layout.addWidget(self.status_label)

        self.frame_state = QTextEdit()
        self.frame_state.setReadOnly(True)
        status_layout.addWidget(self.frame_state)

        # Отдельная от структуры кадра информация о соединении.
        self.tcp_state_label = QLabel("TCP: CLOSED")
        self.tcp_state_label.setStyleSheet("font-weight: bold;")
        status_layout.addWidget(self.tcp_state_label)
        status_layout.addWidget(QLabel("Сегменты (SN,AN,SYN,ACK,FIN):"))
        self.tcp_segments_view = QTextEdit()
        self.tcp_segments_view.setReadOnly(True)
        self.tcp_segments_view.setMaximumHeight(80)
        status_layout.addWidget(self.tcp_segments_view)

        status_group.setLayout(status_layout)
        layout.addWidget(status_group)

        # Заголовок в порядке отображения: Данные — четвёртыми.
        self.frame_state.setPlainText(
            "Флаг Тип_кадра Номер_кадра Данные "
            "Контрольная_сумма FCS"
        )

    # ========================================================
    # УПРАВЛЕНИЕ АЛГОРИТМОМ TCP
    # ========================================================

    def on_tcp_toggled(self, checked: bool):
        if checked:
            # Включение TCP запрещает эмуляцию ошибок и CSMA/CD (ЛР3, ЛР4).
            self.error_checkbox.setChecked(False)
            self.csma_checkbox.setChecked(False)
            self.error_checkbox.setEnabled(False)
            self.csma_checkbox.setEnabled(False)
            # Эмуляция недетерминированности доступна только внутри TCP.
            self.tcp_nondet_checkbox.setEnabled(True)
        else:
            self.tcp_nondet_checkbox.setChecked(False)
            self.tcp_nondet_checkbox.setEnabled(False)
            self.error_checkbox.setEnabled(True)
            self.csma_checkbox.setEnabled(True)
        self.reset_tcp_state()

    def reset_tcp_state(self):
        self.tcp_retry_timer.stop()
        self.tcp_hold_timer.stop()
        self.tcp_timewait_timer.stop()
        self.tx_timer.stop()
        self.tx_wire = b''
        self.tx_queue.clear()
        self.tcp_send_buffer.clear()
        self.tcp_receive_buffer.clear()
        self.tcp_unacked.clear()
        self.tcp_state = 'CLOSED'
        self.tcp_dup_acks = 0
        self.tcp_fast_retransmitted.clear()
        self.tcp_close_after_flush = False
        self.tcp_state_label.setText(f'TCP: {self.tcp_state}')

    # ========================================================
    # УПРАВЛЕНИЕ COM-ПОРТОМ
    # ========================================================

    def update_ports(self):
        self.port_combo.clear()
        self.port_combo.addItem('')
        ports = sorted(port.device for port in serial.tools.list_ports.comports())
        self.port_combo.addItems(ports)
        self.port_combo.setCurrentIndex(0)

    def get_baudrate(self):
        try:
            return int(self.baudrate_combo.currentText())
        except ValueError:
            return 9600

    def try_open_port(self, port_name):
        port_name = port_name.strip()
        if not port_name:
            return
        try:
            if self.serial.is_open:
                if self.reader_thread:
                    self.reader_thread.stop()
                    self.reader_thread = None
                self.serial.close()

            # Имя порта передаём pyserial точно так же, как в рабочей ЛР3.
            # Для COM10 и выше pyserial сам добавляет системный префикс.
            self.serial.port = port_name
            self.serial.baudrate = self.get_baudrate()
            self.serial.parity = serial.PARITY_NONE
            self.serial.stopbits = serial.STOPBITS_ONE
            self.serial.bytesize = serial.EIGHTBITS
            self.serial.timeout = 0.1
            # Передаём произвольные байты кадра и Jam без управления потоком.
            self.serial.xonxoff = False
            self.serial.rtscts = False
            self.serial.dsrdtr = False
            self.serial.open()

            self.port_combo.setEnabled(False)
            self.tx_timer.stop()
            self.tx_wire = b''
            self.tx_queue.clear()
            self.tx_buffer.clear()
            self.rx_buffer.clear()
            self.receiving_frame = False
            self.rx_wire.clear()
            self.rx_byte_collisions = 0
            self.rx_error_reported = False
            self.rx_decoder.reset()
            self.reset_tcp_state()

            self.reader_thread = SerialReaderThread(self.serial)
            self.reader_thread.data_received.connect(self.receive_data)
            self.reader_thread.error_occurred.connect(self.show_error)
            self.reader_thread.start()

        except Exception as exc:
            self.show_error(f'Не удалось открыть порт: {exc}')
            self.port_combo.setCurrentIndex(0)

    def update_baudrate(self):
        new_baud = self.get_baudrate()
        if not self.serial.is_open or self.tx_wire or self.serial.baudrate == new_baud:
            return
        try:
            # Меняем скорость между кадрами, включая последние байты в драйвере.
            self.serial.flush()
            if self.reader_thread:
                self.reader_thread.stop()
                self.reader_thread = None
            self.serial.close()
            self.serial.baudrate = new_baud
            self.serial.open()

            self.reader_thread = SerialReaderThread(self.serial)
            self.reader_thread.data_received.connect(self.receive_data)
            self.reader_thread.error_occurred.connect(self.show_error)
            self.reader_thread.start()
        except Exception as exc:
            if not self.serial.is_open:
                self.port_combo.setEnabled(True)
                self.port_combo.setCurrentIndex(0)
            self.show_error(f'Не удалось изменить скорость: {exc}')

    # ========================================================
    # ПЕРЕДАЧА ДАННЫХ
    # ========================================================

    def send_data(self, char: str):
        if not self.serial.is_open:
            self.show_error('Сначала выберите COM-порт.')
            return
        try:
            encoded = char.encode('utf-8')
        except UnicodeEncodeError as exc:
            self.show_error(f'Ошибка передачи: {exc}')
            return

        if self.tcp_checkbox.isChecked():
            # Новая буферизация TCP: данные накапливаются до формирования кадров.
            self.tcp_send_buffer.extend(encoded)
            # Закрытие после подтверждения всех отправленных данных.
            self.tcp_close_after_flush = True
            self.tcp_start_connection()
            self.tcp_process()
            return

        self.tx_buffer.extend(encoded)
        while len(self.tx_buffer) >= MAX_DATA_SIZE:
            block = bytes(self.tx_buffer[:MAX_DATA_SIZE])
            del self.tx_buffer[:MAX_DATA_SIZE]
            # У каждого символа UTF-8 ровно один байт с префиксом, отличным от 10.
            chars_in_frame = sum(byte & 0xC0 != 0x80 for byte in block)
            self.tx_queue.append((block, chars_in_frame))
        self.schedule_transmission()

    def schedule_transmission(self):
        if not self.tx_queue or self.tx_wire:
            return
        if self.tcp_checkbox.isChecked():
            # Короткая задержка СПД: за это время в очереди могут собраться
            # несколько сегментов, чтобы перепутывание было заметно.
            if not self.tcp_hold_timer.isActive():
                self.tcp_hold_timer.start(TCP_NETWORK_HOLD_MS)
        elif not self.tx_timer.isActive():
            self.tx_timer.start(0)

    def transmit_next(self):
        if not self.serial.is_open:
            return
        try:
            if self.tx_wire:
                self.transmit_csma_byte()
            elif self.tx_queue:
                if self.tcp_checkbox.isChecked():
                    # Эмуляция недетерминированности СПД — последний шаг
                    # перед передачей уже сформированных кадров.
                    self.apply_tcp_network_effects()
                    if not self.tx_queue:
                        return
                    wire, chars, frame = self.tx_queue.popleft()
                    self.start_tcp_frame(wire, chars, frame)
                else:
                    self.start_frame(*self.tx_queue.popleft())
        except Exception as exc:
            self.finish_frame(f'Ошибка передачи кадра: {exc}')

    def apply_tcp_network_effects(self):
        """Потеря одного случайного сегмента и перепутывание двух случайных."""
        if not self.tcp_nondet_checkbox.isChecked():
            return
        if not self.tx_queue:
            return

        if random.random() < TCP_LOSS_PROBABILITY:
            position = random.randrange(len(self.tx_queue))
            del self.tx_queue[position]

        if len(self.tx_queue) >= 2 and random.random() < TCP_REORDER_PROBABILITY:
            first, second = random.sample(range(len(self.tx_queue)), 2)
            self.tx_queue[first], self.tx_queue[second] = (
                self.tx_queue[second], self.tx_queue[first]
            )

    def start_tcp_frame(self, wire_bytes: bytes, chars: int, frame: Frame):
        body_bits = bytes_to_bits(frame.body_bytes())
        stuffed_bits, _ = bit_stuff_with_map(body_bits)
        self.tx_frame_chars = chars
        self.tx_collisions = 0
        # Эмуляция ошибок ЛР3 при включённом TCP запрещена.
        self.show_last_frame(frame, body_bits, stuffed_bits, stuffed_bits, None)
        self.write_bytes(wire_bytes)
        self.finish_frame()

    def start_frame(self, data: bytes, chars_in_frame: int):
        frame = Frame(data)
        body_bits = bytes_to_bits(frame.body_bytes())
        stuffed_bits, logical_to_raw = bit_stuff_with_map(body_bits)
        errored_bits = stuffed_bits
        error_raw_position = None

        # Эмуляция ошибки ЛР3 независима от CSMA/CD.
        if self.error_checkbox.isChecked() and random.random() < 0.1:
            candidates = safe_data_error_positions(stuffed_bits, logical_to_raw)
            _, error_raw_position = random.choice(candidates)
            raw = list(stuffed_bits)
            raw[error_raw_position] = str(int(raw[error_raw_position]) ^ 1)
            errored_bits = ''.join(raw)

        self.tx_frame_chars = chars_in_frame
        self.tx_collisions = 0
        self.show_last_frame(frame, body_bits, stuffed_bits, errored_bits, error_raw_position)

        wire_bytes = FRAME_FLAG + bits_to_bytes(errored_bits)
        if self.csma_checkbox.isChecked():
            self.tx_wire = wire_bytes
            self.tx_byte_index = 0
            self.reset_byte_attempts()
            self.tx_phase = 'listen'
            self.tx_timer.start(0)
        else:
            self.write_bytes(wire_bytes)
            self.finish_frame()

    def write_bytes(self, data: bytes):
        # Частичная запись не должна обрывать кадр: дописываем остаток.
        offset = 0
        while offset < len(data):
            written = self.serial.write(data[offset:])
            if written is None or written <= 0:
                raise IOError(f'COM-порт не передал оставшиеся {len(data) - offset} байт.')
            offset += written
        # На физическом порту запись в драйвер ещё не означает окончание
        # передачи. Ожидаем опустошения выходной очереди перед следующим
        # этапом алгоритма или завершением кадра. Это не подтверждение приёма.
        self.serial.flush()

    def wire_time_ms(self, byte_count: int) -> int:
        return ceil(1000 * UART_BITS_PER_BYTE * byte_count / self.serial.baudrate)

    def transmit_csma_byte(self):
        """Основной алгоритм варианта 1: порядок действий и вызовы подпрограмм.

        Одна попытка относится к одному байту, а не ко всему кадру.
        QTimer продолжает этот же алгоритм после ожидания, без параллельных
        попыток. Пакетный режим и поздняя коллизия в варианте 1 отсутствуют.
        """
        # Завершение обработки последнего байта кадра.
        if self.is_frame_transmission_finished():
            self.finish_frame()
            return

        if self.tx_phase == 'listen':
            # 1. Счётчик обнулён перед первым байтом и после успеха предыдущего.
            # 2. прослушиваем канал. Занятость не увеличивает счётчик попыток.
            if self.is_channel_busy():
                self.wait_for_channel()
                return

            # 3. Начинаем эмуляцию передачи байта и ожидаем её завершения.
            self.start_byte_transmission()
            return

        if self.tx_phase == 'detect':
            # 4. после попытки проверяем наличие коллизии.
            if not self.is_collision_detected():
                self.complete_byte_transmission()
                return

            # 5. передаём Jam и ожидаем его передачи.
            self.send_jam_signal()
            return

        if self.tx_phase == 'jam':
            # 6. После Jam увеличиваем счётчик неудачных попыток этого байта.
            self.increment_byte_attempts()

            # 7. После 16 неудачных попыток завершаем передачу с ошибкой.
            if self.is_byte_attempt_limit_reached():
                self.finish_frame(
                    f'Не удалось передать кадр: {MAX_BYTE_ATTEMPTS} '
                    'коллизий при передаче одного байта.'
                )
                return

            # 8. разыгрываем и выдерживаем задержку.
            # После неё возвращаемся к прослушиванию канала.
            self.wait_random_backoff()

    def is_frame_transmission_finished(self) -> bool:
        return self.tx_byte_index == len(self.tx_wire)

    def reset_byte_attempts(self):
        self.tx_byte_attempts = 0

    def is_byte_attempt_limit_reached(self) -> bool:
        return self.tx_byte_attempts >= MAX_BYTE_ATTEMPTS

    def calculate_slot_time(self) -> int:
        # Слот длиннее передачи Jam на время одного байта; минимум 10 мс
        # нужен для таймера Qt. Это масштаб эмуляции поверх COM, не Ethernet.
        return max(MIN_SLOT_MS, self.wire_time_ms(len(JAM_SIGNAL) + 1))

    def is_channel_busy(self) -> bool:
        # Вариант 1: при каждом прослушивании канал занят с вероятностью 10%.
        return random.random() < CHANNEL_BUSY_PROBABILITY

    def wait_for_channel(self):
        self.tx_timer.start(self.calculate_slot_time())

    def start_byte_transmission(self):
        # Эмулируем попытку длительностью в один байт 8N1.
        # Условно столкнувшийся байт не доставляем через реальный COM:
        # успешный байт будет записан в complete_byte_transmission(),
        # а коллизия будет передана приёмнику настоящим Jam-сигналом.
        # Поэтому повторные попытки не создают дубликатов в принятом кадре.
        self.tx_phase = 'detect'
        self.tx_timer.start(self.wire_time_ms(1))

    def is_collision_detected(self) -> bool:
        # Вариант 1: коллизия отдельного байта с вероятностью 40%.
        return random.random() < BYTE_COLLISION_PROBABILITY

    def send_jam_signal(self):
        self.write_bytes(JAM_SIGNAL)
        self.tx_collisions += 1
        self.refresh_frame_state()
        self.tx_phase = 'jam'
        self.tx_timer.start(self.wire_time_ms(len(JAM_SIGNAL)))

    def increment_byte_attempts(self):
        self.tx_byte_attempts += 1

    def calculate_backoff_delay(self, slot_ms: int) -> int:
        # Стандартная усечённая двоичная экспоненциальная задержка:
        # delay = r * slot, r из [0, 2**k - 1], k = min(n, 10).
        # n — число коллизий текущего байта, предел — 16 попыток.
        k = min(self.tx_byte_attempts, BACKOFF_EXPONENT_LIMIT)
        return random.randrange(2 ** k) * slot_ms

    def wait_random_backoff(self):
        delay_ms = self.calculate_backoff_delay(self.calculate_slot_time())
        self.tx_phase = 'listen'
        self.tx_timer.start(delay_ms)

    def complete_byte_transmission(self):
        # Доставляем успешно переданный в модели байт через COM ровно один раз.
        current_byte = self.tx_wire[self.tx_byte_index:self.tx_byte_index + 1]
        self.write_bytes(current_byte)
        self.tx_byte_index += 1
        self.reset_byte_attempts()
        self.tx_phase = 'listen'
        self.tx_timer.start(self.wire_time_ms(1))

    def finish_frame(self, error=None):
        self.tx_timer.stop()
        self.tx_phase = 'listen'
        self.tx_wire = b''
        if error is None and not self.tcp_checkbox.isChecked():
            # В TCP символы считаются после подтверждения их приёма ( ACK ).
            self.tx_count += self.tx_frame_chars
            self.status_label.setText(f'Передано символов: {self.tx_count}')
        else:
            if error is not None:
                self.show_error(error)
        self.update_baudrate()
        if self.tx_queue and self.serial.is_open:
            self.schedule_transmission()

    # ========================================================
    # TCP-ПРОЦЕСС: УСТАНОВЛЕНИЕ, ПЕРЕДАЧА И ЗАКРЫТИЕ СОЕДИНЕНИЯ
    # ========================================================

    def tcp_set_state(self, state: str):
        self.tcp_state = state
        self.tcp_update_state_label()

    def tcp_update_state_label(self):
        self.tcp_state_label.setText(
            f'TCP: {self.tcp_state} '
            f'SN={self.tcp_snd_nxt:08b} AN={self.tcp_rcv_nxt:08b} '
            f'неподтв.={len(self.tcp_unacked):08b}'
        )

    def tcp_log_segment(self, segment: TcpSegment):
        # Значения всех полей в двоичном виде. Сегменты разделяются пробелами,
        # поля одного сегмента — запятыми. Вывод накапливается последовательно.
        fields = (
            f'SN={segment.sn:08b}',
            f'AN={segment.an:08b}',
            f'SYN={int(segment.syn):01b}',
            f'ACK={int(segment.ack):01b}',
            f'FIN={int(segment.fin):01b}',
        )
        cursor = self.tcp_segments_view.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText(','.join(fields) + ' ')

    def tcp_queue_segment(self, segment: TcpSegment, consumed: int = 0,
                          is_data: bool = False):
        # Формирование кадра: поля TCP, данные, контрольная сумма, FCS,
        # бит-стаффинг. Эмуляция СПД вызывается позже, перед передачей.
        frame = Frame(
            segment.payload,
            sn=segment.sn,
            an=segment.an,
            flags=segment.flags,
            data_length=len(segment.payload)
        )
        body_bits = bytes_to_bits(frame.body_bytes())
        stuffed_bits, _ = bit_stuff_with_map(body_bits)
        wire = FRAME_FLAG + bits_to_bytes(stuffed_bits)
        chars = sum(byte & 0xC0 != 0x80 for byte in segment.payload)
        self.tx_queue.append((wire, chars, frame))
        self.tcp_log_segment(segment)

        # SYN, данные и FIN занимают место в кольце номеров байтов.
        if consumed:
            self.tcp_unacked[segment.sn] = {
                'segment': segment,
                'attempts': 0,
                'consumed': consumed,
                'is_data': is_data,
                'chars': chars,
            }
            self.tcp_retry_timer.start(TCP_RETRY_TIMEOUT_MS)
        self.schedule_transmission()

    def tcp_start_connection(self):
        # Инициатором становится сторона, у которой появились данные.
        if self.tcp_state != 'CLOSED':
            return
        self.tcp_iss = random.randrange(TCP_SEQUENCE_MODULO)
        self.tcp_snd_una = self.tcp_iss
        self.tcp_snd_nxt = advance_sn(self.tcp_iss, 1)
        self.tcp_set_state('SYN_SENT')
        self.tcp_queue_segment(
            TcpSegment(self.tcp_iss, 0, TCP_FLAG_SYN), consumed=1
        )

    def tcp_passive_open(self, segment: TcpSegment):
        self.tcp_irs = segment.sn
        self.tcp_rcv_nxt = advance_sn(segment.sn, 1)
        self.tcp_iss = random.randrange(TCP_SEQUENCE_MODULO)
        self.tcp_snd_una = self.tcp_iss
        self.tcp_snd_nxt = advance_sn(self.tcp_iss, 1)
        self.tcp_set_state('SYN_RCVD')
        self.tcp_queue_segment(
            TcpSegment(
                self.tcp_iss, self.tcp_rcv_nxt,
                TCP_FLAG_SYN | TCP_FLAG_ACK
            ),
            consumed=1
        )

    def tcp_send_ack(self):
        self.tcp_queue_segment(
            TcpSegment(self.tcp_snd_nxt, self.tcp_rcv_nxt, TCP_FLAG_ACK)
        )
        self.tcp_update_state_label()

    def tcp_send_fin(self):
        segment = TcpSegment(
            self.tcp_snd_nxt, self.tcp_rcv_nxt,
            TCP_FLAG_FIN | TCP_FLAG_ACK
        )
        self.tcp_snd_nxt = advance_sn(self.tcp_snd_nxt, 1)
        if self.tcp_state == 'ESTABLISHED':
            self.tcp_set_state('FIN_WAIT_1')
        elif self.tcp_state == 'CLOSE_WAIT':
            # Ответ на FIN партнёра: ждём подтверждения своего FIN.
            self.tcp_set_state('LAST_ACK')
        self.tcp_queue_segment(segment, consumed=1)
        self.tcp_update_state_label()

    def tcp_has_unacked_data(self) -> bool:
        return any(info['is_data'] for info in self.tcp_unacked.values())

    def tcp_ack_in_window(self, an: int) -> bool:
        # Подтверждение должно лежать между snd_una и snd_nxt по кольцу.
        return (
            seq_distance(self.tcp_snd_una, an)
            <= seq_distance(self.tcp_snd_una, self.tcp_snd_nxt)
        )

    def tcp_process(self):
        # Основная передача: по одному сегменту за раз («маятником»).
        if self.tcp_state not in ('ESTABLISHED', 'CLOSE_WAIT'):
            return
        if (self.tcp_close_after_flush
                and not self.tcp_send_buffer
                and not self.tcp_has_unacked_data()):
            self.tcp_send_fin()
            return
        if not self.tcp_send_buffer or self.tcp_has_unacked_data():
            return

        payload = bytes(self.tcp_send_buffer[:TCP_MSS])
        del self.tcp_send_buffer[:TCP_MSS]
        segment = TcpSegment(
            self.tcp_snd_nxt, self.tcp_rcv_nxt, TCP_FLAG_ACK, payload
        )
        self.tcp_snd_nxt = advance_sn(self.tcp_snd_nxt, len(payload))
        self.tcp_queue_segment(segment, consumed=len(payload), is_data=True)
        self.tcp_update_state_label()

    def tcp_handle_ack(self, segment: TcpSegment):
        if not segment.ack or not self.tcp_ack_in_window(segment.an):
            return
        an = segment.an

        if self.tcp_state == 'SYN_RCVD':
            if an == self.tcp_snd_nxt:
                self.tcp_snd_una = an
                self.tcp_unacked.clear()
                self.tcp_retry_timer.stop()
                self.tcp_set_state('ESTABLISHED')
                self.tcp_dup_acks = 0
                self.tcp_fast_retransmitted.clear()
                self.tcp_process()
            return

        if not self.tcp_unacked:
            return

        progressed = False
        acked_chars = 0
        for sn, info in list(self.tcp_unacked.items()):
            end = advance_sn(sn, info['consumed'])
            if (seq_distance(self.tcp_snd_una, end)
                    <= seq_distance(self.tcp_snd_una, an)):
                del self.tcp_unacked[sn]
                progressed = True
                if info['is_data']:
                    acked_chars += info['chars']
                if info['segment'].fin:
                    if self.tcp_state == 'LAST_ACK':
                        self.tcp_set_state('CLOSED')
                        self.tcp_retry_timer.stop()
                    elif self.tcp_state == 'FIN_WAIT_1':
                        self.tcp_set_state('FIN_WAIT_2')

        if progressed:
            self.tcp_snd_una = an
            self.tcp_dup_acks = 0
            self.tcp_fast_retransmitted.clear()
            if acked_chars:
                self.tx_count += acked_chars
                self.status_label.setText(f'Передано символов: {self.tx_count}')
            if self.tcp_unacked:
                self.tcp_retry_timer.start(TCP_RETRY_TIMEOUT_MS)
            else:
                self.tcp_retry_timer.stop()
            self.tcp_process()
            self.tcp_update_state_label()
            return

        #Fast Retransmit (вариант 1): три дублирующих ACK подряд
        # означают потерю сегмента. Повторная передача без ожидания RTO.
        if an == self.tcp_snd_una and self.tcp_has_unacked_data():
            self.tcp_dup_acks += 1
            if self.tcp_dup_acks >= TCP_DUP_ACK_THRESHOLD:
                oldest_sn = next(
                    sn for sn, info in self.tcp_unacked.items()
                    if info['is_data']
                )
                if oldest_sn not in self.tcp_fast_retransmitted:
                    info = self.tcp_unacked[oldest_sn]
                    info['attempts'] += 1
                    self.tcp_queue_segment(info['segment'], consumed=0)
                    self.tcp_fast_retransmitted.add(oldest_sn)
                    self.tcp_retry_timer.start(TCP_RETRY_TIMEOUT_MS)
                self.tcp_dup_acks = 0

    def tcp_deliver_data(self, payload: bytes):
        # Разобранный кадр попадает в буфер приёма TCP только в порядке SN.
        if not payload:
            return
        text = self.rx_decoder.decode(payload, final=False)
        if text:
            self.output_field.moveCursor(QTextCursor.MoveOperation.End)
            self.output_field.insertPlainText(text)
            self.output_field.ensureCursorVisible()

    def tcp_consume_segment(self, segment: TcpSegment):
        if segment.payload:
            self.tcp_deliver_data(segment.payload)
            self.tcp_rcv_nxt = advance_sn(
                self.tcp_rcv_nxt, len(segment.payload)
            )
        if segment.fin:
            self.tcp_rcv_nxt = advance_sn(self.tcp_rcv_nxt, 1)
            self.tcp_on_fin()
        self.tcp_update_state_label()

    def tcp_drain_receive_buffer(self):
        # Доставка всех сегментов, которые ждали в буфере приёма TCP.
        while True:
            segment = self.tcp_receive_buffer.pop(self.tcp_rcv_nxt, None)
            if segment is None:
                break
            self.tcp_consume_segment(segment)

    def tcp_accept_segment(self, segment: TcpSegment) -> bool:
        if segment.sn == self.tcp_rcv_nxt:
            self.tcp_consume_segment(segment)
            self.tcp_drain_receive_buffer()
            return True
        # Перепутанный сегмент из будущего хранится до своего SN.
        offset = seq_distance(self.tcp_rcv_nxt, segment.sn)
        if 0 < offset < TCP_SEQUENCE_MODULO // 2:
            self.tcp_receive_buffer.setdefault(segment.sn, segment)
        return False

    def tcp_on_fin(self):
        if self.tcp_state == 'ESTABLISHED':
            self.tcp_set_state('CLOSE_WAIT')
            self.tcp_close_after_flush = True
            self.tcp_process()
        elif self.tcp_state in ('FIN_WAIT_1', 'FIN_WAIT_2'):
            self.tcp_set_state('TIME_WAIT')
            self.tcp_timewait_timer.start(TCP_TIME_WAIT_MS)

    def tcp_process_segment(self, segment: TcpSegment):
        if not self.tcp_checkbox.isChecked():
            return

        if segment.syn:
            if self.tcp_state == 'CLOSED':
                self.tcp_passive_open(segment)
                return
            if self.tcp_state == 'SYN_SENT':
                # Обычный ответ SYN-ACK или одновременное открытие.
                self.tcp_irs = segment.sn
                self.tcp_rcv_nxt = advance_sn(segment.sn, 1)
                if (segment.ack
                        and segment.an == self.tcp_snd_nxt
                        and self.tcp_ack_in_window(segment.an)):
                    self.tcp_snd_una = segment.an
                    self.tcp_unacked.clear()
                    self.tcp_retry_timer.stop()
                    self.tcp_set_state('ESTABLISHED')
                    self.tcp_send_ack()
                    self.tcp_process()
                else:
                    self.tcp_set_state('SYN_RCVD')
                    self.tcp_queue_segment(
                        TcpSegment(
                            self.tcp_iss, self.tcp_rcv_nxt,
                            TCP_FLAG_SYN | TCP_FLAG_ACK
                        ),
                        consumed=1
                    )
                return
            if self.tcp_state == 'SYN_RCVD':
                if not segment.ack:
                    # Повторный SYN: отвечаем тем же SYN-ACK.
                    self.tcp_queue_segment(
                        TcpSegment(
                            self.tcp_iss, self.tcp_rcv_nxt,
                            TCP_FLAG_SYN | TCP_FLAG_ACK
                        )
                    )
                    return
            else:
                self.tcp_send_ack()
                return

        self.tcp_handle_ack(segment)

        if self.tcp_state in (
            'ESTABLISHED', 'FIN_WAIT_1', 'FIN_WAIT_2',
            'CLOSE_WAIT', 'LAST_ACK', 'TIME_WAIT'
        ):
            if segment.payload or segment.fin:
                self.tcp_accept_segment(segment)
                # Кумулятивное подтверждение: AN — следующий ожидаемый байт.
                self.tcp_send_ack()

    def tcp_on_retry_timeout(self):
        if not self.tcp_unacked or not self.serial.is_open:
            return
        sn = next(iter(self.tcp_unacked))
        info = self.tcp_unacked[sn]
        info['attempts'] += 1
        if info['attempts'] > TCP_MAX_RETRIES:
            error = 'TCP: превышено число повторных передач, соединение сброшено.'
            self.reset_tcp_state()
            self.show_error(error)
            return
        # После тайм-аута Fast Retransmit может сработать снова.
        self.tcp_fast_retransmitted.clear()
        self.tcp_dup_acks = 0
        self.tcp_queue_segment(info['segment'], consumed=0)
        self.tcp_retry_timer.start(TCP_RETRY_TIMEOUT_MS)
        self.tcp_update_state_label()

    def tcp_on_timewait_timeout(self):
        self.tcp_set_state('CLOSED')

    # ========================================================
    # ОТОБРАЖЕНИЕ КАДРА
    # Порядок отображения: Флаг, Тип_кадра, Номер_кадра,
    # Данные (4-е), Контрольная_сумма, FCS.
    # Подчёркивание как в lab3.py:
    #   строка 2 — только вставленные нули;
    #   строка 3 — только инвертированный бит ошибки.
    # ========================================================

    def show_last_frame(
        self,
        frame,
        before_bits,
        stuffed_bits,
        errored_bits,
        error_raw_position=None
    ):
        body = frame.body_bytes()
        flag_bits = bytes_to_bits(FRAME_FLAG)

        _, logical_to_raw = bit_stuff_with_map(before_bits)

        inserted_raw_positions = {
            logical_to_raw[i] + 1
            for i in range(len(logical_to_raw) - 1)
            if logical_to_raw[i + 1] > logical_to_raw[i] + 1
        }

        fields = [
            ('Флаг', flag_bits, None, None),
            ('Тип_кадра',
             bytes_to_bits(body[TYPE_OFFSET:TYPE_OFFSET + 1]),
             TYPE_OFFSET * 8, (TYPE_OFFSET + 1) * 8),
            ('Номер_кадра',
             bytes_to_bits(body[NUMBER_OFFSET:NUMBER_OFFSET + 1]),
             NUMBER_OFFSET * 8, (NUMBER_OFFSET + 1) * 8),
            ('Данные',
             bytes_to_bits(body[DATA_OFFSET:DATA_END]),
             DATA_OFFSET * 8, DATA_END * 8),
            ('Контрольная_сумма',
             bytes_to_bits(body[CHECKSUM_OFFSET:CHECKSUM_OFFSET + 1]),
             CHECKSUM_OFFSET * 8, (CHECKSUM_OFFSET + 1) * 8),
            ('FCS',
             bytes_to_bits(body[FCS_OFFSET:FCS_OFFSET + FCS_SIZE]),
             FCS_OFFSET * 8, (FCS_OFFSET + FCS_SIZE) * 8),
        ]

        labels = ' '.join(item[0] for item in fields)
        before_values = []
        after_values = []
        error_values = []

        for (label, bits, logical_start, logical_end) in fields:
            # Флаг передаётся без стаффинга — одинаков во всех строках.
            if logical_start is None:
                before_values.append(bits_html(bits))
                after_values.append(bits_html(bits))
                error_values.append(bits_html(bits))
                continue

            # Первая строка: исходные биты, без подчёркиваний.
            before_values.append(bits_html(bits))

            raw_start = logical_to_raw[logical_start]
            if logical_end < len(logical_to_raw):
                raw_end = logical_to_raw[logical_end]
            else:
                raw_end = len(stuffed_bits)

            stuffed_field = stuffed_bits[raw_start:raw_end]

            # Вторая строка: подчёркнуты только вставленные нули.
            inserted_in_field = [
                position - raw_start
                for position in inserted_raw_positions
                if raw_start <= position < raw_end
            ]
            after_values.append(
                bits_html(stuffed_field, inserted_in_field, group_bytes=True)
            )

            # Третья строка: подчёркнут только бит ошибки.
            # Вставленные нули здесь НЕ подчёркиваются.
            error_underlines = []
            if (error_raw_position is not None
                    and raw_start <= error_raw_position < raw_end):
                error_underlines.append(error_raw_position - raw_start)

            error_values.append(
                bits_html(
                    errored_bits[raw_start:raw_end],
                    error_underlines,
                    group_bytes=True
                )
            )

        # Неразрывные пробелы между полями — чтобы QTextEdit
        # не переносил строку после «Флага».
        labels_html = labels.replace(' ', '&nbsp;')
        before_html = ' '.join(before_values).replace(' ', '&nbsp;')
        after_html = ' '.join(after_values).replace(' ', '&nbsp;')
        error_html = ' '.join(error_values).replace(' ', '&nbsp;')

        self.tx_frame_html = (
            f'{labels_html}<br>'
            f'{before_html}<br>'
            f'{after_html}<br>'
            f'{error_html}'
        )
        self.refresh_frame_state()

    def refresh_frame_state(self):
        collision_line = ''
        if self.tx_collisions:
            stars = ' '.join(['*'] * self.tx_collisions)
            collision_line = f'Коллизии: {stars}<br>'
        self.frame_state.setHtml(
            f'<div style="white-space: pre-wrap;">{collision_line}{self.tx_frame_html}</div>'
        )

    # ========================================================
    # ПРИЁМ ДАННЫХ
    # ========================================================

    def report_receive_error(self, message: str):
        # Сообщаем о потере синхронизации один раз до следующего принятого
        # кадра. Служебные и отброшенные байты не превращаем в символы '?'.
        if not self.rx_error_reported:
            self.output_field.append(f'[Ошибка приёма] {message}')
            self.rx_error_reported = True

    def receive_data(self, raw_data: bytes):
        self.rx_wire.extend(raw_data)
        while (jam_pos := self.rx_wire.find(JAM_SIGNAL)) >= 0:
            self.receive_frame_bytes(self.rx_wire[:jam_pos])
            del self.rx_wire[:jam_pos + len(JAM_SIGNAL)]
            self.rx_byte_collisions += 1
            if self.rx_byte_collisions == MAX_BYTE_ATTEMPTS:
                # Отправитель прекратил передачу кадра. Следующие данные
                # принимаем с нового флага, сбросив неполный символ UTF-8.
                self.rx_buffer.clear()
                self.receiving_frame = False
                self.rx_decoder.reset()

        # Сохраняем только возможное начало Jam-сигнала между чтениями из COM-порта.
        end = len(self.rx_wire)
        for size in range(len(JAM_SIGNAL) - 1, 0, -1):
            if self.rx_wire.endswith(JAM_SIGNAL[:size]):
                end -= size
                break
        self.receive_frame_bytes(self.rx_wire[:end])
        del self.rx_wire[:end]

    def receive_frame_bytes(self, data: bytes):
        if not data:
            return
        self.rx_byte_collisions = 0
        self.rx_buffer.extend(data)

        while True:
            if not self.receiving_frame:
                flag_pos = self.rx_buffer.find(FRAME_FLAG)
                if flag_pos < 0:
                    keep = max(0, FLAG_SIZE - 1)
                    if len(self.rx_buffer) > keep:
                        del self.rx_buffer[:-keep]
                        self.report_receive_error(
                            'Не найден флаг кадра. Проверьте одинаковые версии '
                            'программы и настройки порта на обоих ПК.'
                        )
                    return
                del self.rx_buffer[:flag_pos + FLAG_SIZE]
                self.receiving_frame = True

            # При случайной задержке пауза между байтами не означает обрыв кадра.
            # Если кадр действительно оборвался, следующий флаг отделит его.
            next_flag = self.rx_buffer.find(FRAME_FLAG, 0, MAX_STUFFED_BODY_SIZE + FLAG_SIZE)
            end = next_flag if next_flag >= 0 else MAX_STUFFED_BODY_SIZE
            try:
                logical_bits, raw_consumed_bits = destuff_body(bytes_to_bits(self.rx_buffer[:end]))
                if logical_bits is None:
                    if next_flag < 0 and len(self.rx_buffer) < MAX_STUFFED_BODY_SIZE:
                        return
                    if next_flag < 0:
                        raise ValueError('Превышена допустимая длина тела кадра.')
                    raise ValueError('Неполный кадр перед следующим флагом.')
            except ValueError as exc:
                self.report_receive_error(str(exc))
                self.receiving_frame = False
                self.rx_decoder.reset()
                del self.rx_buffer[:next_flag if next_flag >= 0 else 1]
                continue

            consumed_bytes = (raw_consumed_bits + 7) // 8
            del self.rx_buffer[:consumed_bytes]
            self.receiving_frame = False

            try:
                body = bits_to_bytes(logical_bits)
                if len(body) != BODY_SIZE:
                    raise ValueError('Received body has an incorrect length.')

                data = body[DATA_OFFSET:DATA_END]
                fcs_value = fcs_from_bytes(body[FCS_OFFSET:FCS_OFFSET + FCS_SIZE])

                (corrected_data, corrected_fcs,
                 correction, valid) = correct_single_bit_error(data, fcs_value)

                if not valid:
                    self.report_receive_error('FCS не позволяет исправить повреждённый кадр.')
                    self.rx_decoder.reset()
                    continue

                self.rx_error_reported = False
                if self.tcp_checkbox.isChecked():
                    # После разбора кадра сегмент попадает в буфер приёма TCP.
                    self.tcp_process_segment(tcp_segment_from_body(body))
                    continue

                payload = corrected_data.rstrip(b'\x00')
                text = self.rx_decoder.decode(payload, final=False)
                if text:
                    self.output_field.moveCursor(QTextCursor.MoveOperation.End)
                    self.output_field.insertPlainText(text)
                    self.output_field.ensureCursorVisible()

            except Exception as exc:
                self.report_receive_error(str(exc))
                self.rx_decoder.reset()

    def show_error(self, message: str):
        QMessageBox.warning(self, 'Ошибка', message)

    def closeEvent(self, event):
        self.tx_timer.stop()
        self.tcp_retry_timer.stop()
        self.tcp_hold_timer.stop()
        self.tcp_timewait_timer.stop()
        try:
            if self.reader_thread:
                self.reader_thread.stop()
                self.reader_thread = None
            if self.serial.is_open:
                self.serial.close()
        except Exception:
            pass
        event.accept()

def main():
    app = QApplication(sys.argv)
    window = ComPortApp()
    window.show()
    sys.exit(app.exec())


if __name__ == '__main__':
    main()
