# ЛР6. Алгоритм TCP, вариант 1 — Fast Retransmit.
# Основа — программа ЛР4 (кадры, FCS, бит-стаффинг, CSMA/CD): всё это сохранено.
# Добавлено: буферы TCP (передачи и приёма), подпрограмма TCP-процесса
# (класс TcpConnection), подпрограмма эмуляции недетерминированности СПД
# (потеря 10%, перепутывание 40%), чекбоксы «TCP» и «Недетерминированность СПД»,
# окно «Сегменты» с полями SN, AN, SYN, ACK, FIN всех переданных сегментов.

import sys
import time
import random
import codecs
from collections import deque
from math import ceil

import serial
import serial.tools.list_ports

from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QGridLayout, QVBoxLayout,
    QHBoxLayout, QLabel, QComboBox, QTextEdit,
    QMessageBox, QGroupBox, QCheckBox, QMenu
)
from PyQt6.QtCore import QThread, QTimer, pyqtSignal, Qt
from PyQt6.QtGui import QTextCursor


# ============================================================
# ПАРАМЕТРЫ КАДРА — СОХРАНЕНЫ ИЗ ЛР3/ЛР4
# ============================================================

# Общая часть ЛР3 и ЛР4. Именами отмечены зоны ответственности для отчёта по ЛР6.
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
MAX_STUFFED_BODY_SIZE = 2 * BODY_SIZE

CHANNEL_BUSY_PROBABILITY = 0.10
BYTE_COLLISION_PROBABILITY = 0.40
MAX_BYTE_ATTEMPTS = 16
BACKOFF_EXPONENT_LIMIT = 10
MIN_SLOT_MS = 10
UART_BITS_PER_BYTE = 10

JAM_SIGNAL = FRAME_FLAG + b'\xff'

TYPE_OFFSET = 0
NUMBER_OFFSET = 1
CHECKSUM_OFFSET = 2
DATA_OFFSET = 3
DATA_END = DATA_OFFSET + MAX_DATA_SIZE
FCS_OFFSET = DATA_END
RESERVED_OFFSET = FCS_OFFSET + FCS_SIZE

GENERATOR_POLY = 0b10000001001
CODEWORD_BITS = MAX_DATA_SIZE * 8 + FCS_BITS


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
    found_position = None
    for position in range(CODEWORD_BITS):
        exponent = CODEWORD_BITS - 1 - position
        error_syndrome = polynomial_remainder(1 << exponent, GENERATOR_POLY)
        if error_syndrome == syndrome:
            if found_position is not None:
                return None
            found_position = position
    return found_position


def correct_single_bit_error(data: bytes, fcs_value: int):
    if len(data) != MAX_DATA_SIZE or not 0 <= fcs_value < (1 << FCS_BITS):
        raise ValueError('Invalid data length or FCS value.')

    syndrome = syndrome_for_codeword(data, fcs_value)
    if syndrome == 0:
        return data, fcs_value, None, True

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

    valid = syndrome_for_codeword(corrected_data, corrected_fcs) == 0
    if not valid:
        return data, fcs_value, None, False
    return corrected_data, corrected_fcs, correction, True


class Frame:
    def __init__(self, data: bytes):
        if len(data) > MAX_DATA_SIZE:
            raise ValueError('The data field exceeds the allowed size of 79 bytes.')
        # Короткие данные (сегмент TCP 16 байт) дополняются нулями до 79 байт.
        self.data = data.ljust(MAX_DATA_SIZE, b'\x00')
        self.frame_type = 0
        self.frame_number = 0
        self.checksum = 0
        self.fcs_value = calculate_fcs(self.data)
        self.fcs_bytes = fcs_to_bytes(self.fcs_value)
        self.reserved = bytes(RESERVED_SIZE)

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

    def insertFromMimeData(self, source):
        text = source.text()
        if text:
            self.moveCursor(QTextCursor.MoveOperation.End)
            self.char_pressed.emit(text)
            self.insertPlainText(text)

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


# ==== TCP BEGIN
# ============================================================
# ЛР6: ПРОТОКОЛ TCP (ВАРИАНТ 1 — FAST RETRANSMIT)
# ============================================================

MSS = 16                      # размер сегмента (байт данных)
TX_BUFFER_SIZE = 128          # буфер передачи TCP (= подсообщение)
RX_BUFFER_SIZE = 128          # буфер приёма TCP
MAX_FLIGHT_SEGMENTS = 4       # окно перестановки с учётом трёх дубликатов ACK
DUP_ACK_THRESHOLD = 3         # Fast Retransmit: 3 дубликата ACK
MAX_RETRIES = 8               # лимит повторов на этапе установления связи

FLAG_SYN = 0b001
FLAG_ACK = 0b010
FLAG_FIN = 0b100

# Поля TCP лежат в зарезервированных байтах кадра (по одному байту):
# [0] SN, [1] AN, [2] флаги (SYN, ACK, FIN побитно), [3] длина данных.
RES_SN, RES_AN, RES_FLAGS, RES_LEN = 0, 1, 2, 3

# Влад — вероятности потери и перестановки
TCP_LOSS_PROBABILITY = 0.10       # вариант: потеря одного случайного сегмента
TCP_REORDERING_PROBABILITY = 0.40    # вариант: перепутывание сегментов
TCP_FRAME_BYTES = 110             # оценка длины кадра на линии (для таймеров)
DATA_RTO_MS = 15_000              # время на ручной ввод встречных данных


class Segment:
    __slots__ = ('sn', 'an', 'syn', 'ack', 'fin', 'data', 'abs')

    # Саша Зелень — поля сегмента TCP
    def __init__(self, sn=0, an=0, syn=False, ack=False, fin=False,
                 data=b'', abs_=0):
        self.sn = sn
        self.an = an
        self.syn = syn
        self.ack = ack
        self.fin = fin
        self.data = data
        self.abs = abs_      # абсолютный номер (от ISN) для очереди повторов

    # Саша Зелень — длина сегмента в пространстве номеров
    @property
    def seq_len(self) -> int:
        return len(self.data) + int(self.syn)

    # Саша Зелень — упаковка флагов в один байт
    def flags_byte(self) -> int:
        return ((FLAG_SYN if self.syn else 0)
                | (FLAG_ACK if self.ack else 0)
                | (FLAG_FIN if self.fin else 0))

    # Саша Баяк — двоичное представление полей для журнала
    def log_text(self) -> str:
        return (f'SN={self.sn:08b},AN={self.an:08b},'
                f'SYN={int(self.syn)},ACK={int(self.ack)},FIN={int(self.fin)}')


class TcpConnection:
    """Один конец соединения (не зависит от Qt и COM-порта).

    За ход передаём один сегмент. При наличии данных совмещаем их с ACK.
    В модели лекции третий ACK повторяет ISN клиента. FIN отмечает
    конец данных и не увеличивает номер следующего байта.

    Номера хранятся как абсолютные счётчики от ISN (SYN = 0, первый байт
    данных = 1), в заголовок уходят по модулю 256 (поле SN/AN — 1 байт).
    В пути не бывает больше 4 * MSS байт, поэтому сравнение однозначно.
    """

    # Дима — начальное состояние TCP и связь с приложением
    def __init__(self, send_segment, deliver, tx_done, on_abort, note,
                 fetch_data):
        self.send_segment = send_segment   # (Segment, retransmit: bool)
        self.deliver = deliver             # (bytes) -> приложению
        self.tx_done = tx_done             # (chars) -> всё подтверждено
        self.on_abort = on_abort           # (data, chars, established)
        self.note = note                   # (str) -> событие для интерфейса
        self.fetch_data = fetch_data       # () -> (bytes, chars) | None
        self.handshake_rto_ms = 1300
        self.channel_rng = random
        self.now = 0
        self.state = 'CLOSED'
        self.iss = 0
        self.irs = 0
        self.snd_una = 0
        self.snd_nxt = 0
        self.rcv_nxt = 0
        self.last_ack = None
        self._reset_connection()

    # Дима — сброс состояния перед новым соединением
    def _reset_connection(self):
        # Настя — буфер передаваемых данных
        self.tx_buf = bytearray()
        self.tx_chars = 0
        self.reported_bytes = 0
        self.fin_sent = False
        self.fin_acked = False
        # Настя — очередь повторов и буферы приёма
        self.unacked = []            # очередь повторов
        self.rx_buf = bytearray()    # буфер приёма: данные по порядку
        self.ooo = {}                # сегменты, пришедшие не по порядку
        self.dup_acks = 0
        self.retries = 0
        self.rto_at = None
        self.established = False
        self.peer_fin = False
        # Влад — состояние очереди при перестановке
        self.pending = deque()       # оставшиеся ходы после перестановки
        self.held = None             # ждём второй сегмент с клавиатуры
        self.ahead = None            # отправлен раньше удержанного, ждём ответа
        self.my_turn = False

    # Дима — полный сброс соединения и нумерации
    def hard_reset(self):
        self.last_ack = None
        self.state = 'CLOSED'
        self.iss = self.irs = 0
        self.snd_una = self.snd_nxt = self.rcv_nxt = 0
        self._reset_connection()

    # Настя — выбор тайм-аута рукопожатия или передачи данных
    @property
    def rto_ms(self):
        return DATA_RTO_MS if self.established else self.handshake_rto_ms

    # ---------------- значения для интерфейса ----------------
    # Саша Зелень — номер отправляемого байта
    def sn_wire(self) -> int:
        return (self.iss + self.snd_nxt) % 256

    # Саша Зелень — номер следующего ожидаемого байта
    def an_wire(self) -> int:
        return (self.irs + self.rcv_nxt) % 256

    # Саша Зелень — число неподтверждённых байтов
    def outstanding(self) -> int:
        return (self.snd_nxt - self.snd_una) & 0xFF

    # Настя — заполнение буфера передачи
    def tx_used(self) -> int:
        acked = max(0, min(self.snd_una - 1, len(self.tx_buf)))
        return len(self.tx_buf) - acked

    # Настя — заполнение буфера приёма с учётом перестановок
    def rx_used(self) -> int:
        return len(self.rx_buf) + sum(len(d) for d, _ in self.ooo.values())

    # ---------------- открытие и загрузка данных ----------------
    # Дима — активное открытие соединения
    def open_active(self, data: bytes, chars: int, now: float):
        """Клиент: у нас первыми появились данные — открываем соединение."""
        self.now = now
        self._reset_connection()
        self.iss = random.randrange(256)
        self.irs = 0
        self.snd_una = self.snd_nxt = self.rcv_nxt = 0
        self.tx_buf.extend(data)
        self.tx_chars = chars
        self.state = 'SYN_SENT'
        self._send_seq(syn=True, ack=False)

    # Настя — загрузка полных сегментов из очереди приложения
    def _fill(self):
        # На каждом ходе забираем только полные сегменты текущего подсообщения.
        while len(self.tx_buf) + MSS <= TX_BUFFER_SIZE:
            item = self.fetch_data()
            if not item:
                break
            data, chars = item
            self.tx_buf.extend(data)
            self.tx_chars += chars

    # Дима — передача хода другой стороне
    def _transmit(self, seg: Segment, retransmit: bool):
        if self.held is None:
            self.my_turn = False
        self.send_segment(seg, retransmit)

    # Дима — отправка сегмента с учётом его номера
    def _send_seq(self, **fields):
        self._transmit(self._reserve(**fields), False)

    # Саша Зелень — нумерация сегмента, Настя — очередь повторов и таймер
    def _reserve(self, syn=False, fin=False, data=b'', ack=True):
        seg = Segment(
            sn=(self.iss + self.snd_nxt) % 256,
            an=self.an_wire() if ack else 0,
            syn=syn, ack=ack, fin=fin, data=bytes(data), abs_=self.snd_nxt)
        self.unacked.append(seg)
        self.snd_nxt += seg.seq_len
        if fin:
            self.fin_sent = True
            self._refresh_state()
        if self.rto_at is None:
            self.rto_at = self.now + self.rto_ms
        return seg

    # Дима — подтверждение при рукопожатии и закрытии
    def _send_ack(self, handshake=False):
        sn = self.iss if handshake else self.sn_wire()
        self._transmit(Segment(sn=sn, an=self.an_wire(), ack=True),
                       False)

    # Настя и Саша Зелень — общий повтор по тайм-ауту и при Fast Retransmit
    def _retransmit_first(self):
        # Пока не пришёл ответ на опережающий кадр, повторяем именно его.
        old = self.ahead or self.unacked[0]
        if old in self.pending:
            self.pending.remove(old)
        syn_only = self.state == 'SYN_SENT'
        seg = Segment(sn=old.sn, an=0 if syn_only else self.an_wire(),
                      syn=old.syn, ack=not syn_only,
                      fin=old.fin, data=old.data, abs_=old.abs)
        self._transmit(seg, True)

    # Настя — проверка места в очереди неподтверждённых сегментов
    def _can_send_new(self) -> bool:
        if self.state in ('CLOSED', 'SYN_SENT', 'SYN_RCVD') or self.fin_sent:
            return False
        if len(self.unacked) >= MAX_FLIGHT_SEGMENTS:
            return False
        return len(self.tx_buf) - (self.snd_nxt - 1) > 0

    # Настя — выделение 16 байт, Дима — FIN на последнем сегменте
    def reserve_data(self):
        sent = self.snd_nxt - 1
        chunk = bytes(self.tx_buf[sent:sent + MSS])
        # FIN — признак последних данных.
        return self._reserve(data=chunk, fin=(sent + len(chunk) == TX_BUFFER_SIZE))

    # Влад — выбор сегмента для перестановки и формирование очереди
    def swap_with_next(self, first):
        """При ручном вводе меняем A и B. Если готово больше, возможен D,B,C,A."""
        self.held = None
        available = (len(self.tx_buf) - (self.snd_nxt - 1)) // MSS
        distance = self.channel_rng.randint(1, min(available, MAX_FLIGHT_SEGMENTS - 1))
        batch = [self.reserve_data() for _ in range(distance)]
        self.ahead = batch.pop()
        self.pending.extend(batch)
        self.pending.append(first)
        self.rto_at = self.now + self.rto_ms
        return self.ahead

    # Влад — эмулятор отбросил кадр до записи в порт, ход не израсходован.
    def on_channel_drop(self, seg, retransmit):
        if not seg.data or retransmit:
            return
        # Номер потерянного сегмента остаётся в unacked. Не имитируем ACK
        # и не меняем срок повтора первого неподтверждённого сегмента.
        if self.ahead is seg:
            self.ahead = None
        if self.pending or (not self.fin_sent and len(self.unacked) < MAX_FLIGHT_SEGMENTS):
            self.my_turn = True

    # Дима — чередование передачи данных и подтверждений
    def _emit(self):
        """Сохраняем ход до ввода 16 байт. Подтверждение идёт с данными."""
        self.my_turn = True
        self._fill()
        # Влад — отправка удержанных сегментов по одному за ход
        if self.held is not None:
            if self._can_send_new():
                self._transmit(self.swap_with_next(self.held), False)
            return
        while self.pending and self.pending[0].abs < self.snd_una:
            self.pending.popleft()
        if self.pending:
            seg = self.pending.popleft()
            seg.an = self.an_wire()
            self._transmit(seg, False)
        elif self._can_send_new():
            self._transmit(self.reserve_data(), False)
        elif self.fin_sent and (self.peer_fin or self.fin_acked):
            self._send_ack()
        elif self.unacked and (self.fin_sent or len(self.unacked) >= MAX_FLIGHT_SEGMENTS):
            self._retransmit_first()

    # ---------------- таймер ----------------
    # Настя — контроль таймера и повторная передача
    def poll(self, now: float):
        self.now = now
        if self.state == 'CLOSED':
            return
        if self.unacked and self.rto_at is not None and now >= self.rto_at:
            self.retries += 1
            # Дима — прекращение неудачного рукопожатия
            if self.retries > MAX_RETRIES and not self.established:
                self._abort()
                return
            self.dup_acks = 0
            self.note(f'Таймаут: повтор SN={(self.ahead or self.unacked[0]).sn:08b}')
            self._retransmit_first()
            self.rto_at = now + self.rto_ms
            return
        # Дима — ожидание данных для ответного хода
        if self.my_turn:
            self._emit()

    # ---------------- приём ----------------
    # Дима — рукопожатие, одновременное открытие и повтор последнего ACK
    def on_segment(self, seg: Segment, now: float):
        self.now = now
        st = self.state
        # При потере последнего ACK пир может повторить любой сегмент
        # из последнего неподтверждённого окна, даже после нового SYN.
        if st in ('CLOSED', 'SYN_SENT') and (seg.data or seg.fin) and self.last_ack:
            sn, an = self.last_ack
            if (an - seg.sn - seg.seq_len) % 256 <= MSS * MAX_FLIGHT_SEGMENTS:
                self.send_segment(Segment(sn=sn, an=an, ack=True), True)
            return
        if st in ('LAST_ACK', 'FIN_WAIT_1') and seg.syn and not seg.ack:
            self._retransmit_first()
            return

        if st == 'CLOSED':
            if seg.syn and not seg.ack:
                self._reset_connection()
                self.irs = seg.sn
                self.rcv_nxt = 1
                self.iss = random.randrange(256)
                self.snd_una = self.snd_nxt = 0
                self.state = 'SYN_RCVD'
                self._send_seq(syn=True, ack=True)       # SYN+ACK
            return

        if st == 'SYN_SENT':
            if seg.syn and seg.ack:
                if seg.an != (self.iss + 1) % 256:
                    return
                self.irs = seg.sn
                self.rcv_nxt = 1
                self._process_ack(seg)
                self.state = 'ESTABLISHED'
                self.established = True
                self.retries = 0
                self._send_ack(handshake=True)
                self._emit()
            elif seg.syn:                                 # одновременное открытие
                self.irs = seg.sn
                self.rcv_nxt = 1
                self.state = 'SYN_RCVD'
                self._retransmit_first()
            return

        if st == 'SYN_RCVD':
            if seg.syn and not seg.ack:
                self._retransmit_first()                  # повтор SYN+ACK
                return
            if not seg.ack:
                return
            self._process_ack(seg)
            if self.state == 'SYN_RCVD':
                return
            if seg.syn:
                self._send_ack(handshake=True)
                if self.iss <= self.irs:
                    self._emit()
                return
            # Если третий ACK потерялся, первый сегмент также подтверждает SYN.
            if seg.data:
                self._handle(seg)
            elif self.tx_buf and self.iss <= self.irs:
                self._emit()
            return
        if seg.syn and seg.ack and seg.sn == self.irs and seg.an == (self.iss + 1) % 256:
            self._send_ack(handshake=True)
            return
        if seg.ack and not seg.data and seg.sn == self.irs and self.rcv_nxt == 1:
            return
        self._handle(seg)

    # Дима — проверка завершения обмена после приёма
    def _handle(self, seg: Segment):
        self._handle_inner(seg)
        self._maybe_close()

    # Дима — обработка входящего сегмента и выбор ответа
    def _handle_inner(self, seg: Segment):
        if not seg.ack or seg.syn:
            return
        # Влад — защита от преждевременной отправки удержанного сегмента
        if self.held is not None:
            # Удержанный сегмент ещё не выходил в порт. Повтор предыдущего
            # кадра не может его подтвердить или дать дополнительный ход.
            return
        ack_result = self._process_ack(seg)
        if seg.data:
            off = (seg.sn - self.an_wire()) % 256
            if off >= RX_BUFFER_SIZE or self.peer_fin or self.rcv_nxt + off in self.ooo:
                # Повтор из-за таймаута у отправителя не меняет очередь ходов.
                if ack_result == 'new' and not self.fin_acked:
                    self._emit()
                elif self.unacked and not self.my_turn:
                    self._retransmit_first()
                elif self.fin_acked:
                    self._send_ack()
                return
            self._accept(seg)
        self.ahead = None
        # Саша Зелень — подсчёт повторных AN и запуск Fast Retransmit
        if ack_result == 'dup':
            self.dup_acks += 1
            if self.dup_acks >= DUP_ACK_THRESHOLD and self.unacked:
                self.dup_acks = 0
                self.note(f'Fast Retransmit: повтор SN={self.unacked[0].sn:08b}')
                self._retransmit_first()
                self.rto_at = self.now + self.rto_ms
                return
        if seg.data or (self.peer_fin and not self.fin_acked):
            self._emit()

    # Саша Зелень — обработка кумулятивных подтверждений
    def _process_ack(self, seg: Segment) -> str:
        delta = (seg.an - (self.iss + self.snd_una)) % 256
        outstanding = self.snd_nxt - self.snd_una
        if delta == 0:
            if self.unacked and not seg.syn:
                return 'dup'
            return 'none'
        if delta > outstanding or not any(
                item.abs + item.seq_len == self.snd_una + delta for item in self.unacked):
            return 'old'
        self.snd_una += delta
        while self.unacked and self.unacked[0].abs + self.unacked[0].seq_len <= self.snd_una:
            self.unacked.pop(0)
        self.dup_acks = 0
        self.retries = 0
        self.rto_at = self.now + self.rto_ms if self.unacked else None
        self._after_ack()
        return 'new'

    # Дима — обновление счётчика символов и подтверждение FIN
    def _after_ack(self):
        if self.state == 'SYN_RCVD' and self.snd_una >= 1:
            self.state = 'ESTABLISHED'
            self.established = True
        confirmed = min(len(self.tx_buf), self.snd_una - 1)
        if confirmed > self.reported_bytes:
            self.tx_done(count_chars(self.tx_buf[self.reported_bytes:confirmed]))
            self.reported_bytes = confirmed
        if self.fin_sent and not self.unacked:
            self.fin_acked = True                       # FIN подтверждён
        self._refresh_state()

    # Дима — переходы между состояниями соединения
    def _refresh_state(self):
        if self.state in ('CLOSED', 'SYN_SENT', 'SYN_RCVD'):
            return
        if self.peer_fin:
            self.state = ('LAST_ACK' if self.fin_sent and not self.fin_acked
                          else 'CLOSE_WAIT')
        elif self.fin_sent:
            self.state = 'FIN_WAIT_2' if self.fin_acked else 'FIN_WAIT_1'
        else:
            self.state = 'ESTABLISHED'

    # Настя — приём и восстановление порядка байтов
    def _accept(self, seg: Segment) -> bool:
        """Данные/FIN от пира. True — сегмент пришёл по порядку."""
        off = (seg.sn - (self.irs + self.rcv_nxt)) % 256
        if seg.syn or self.peer_fin:
            return False
        if off == 0:
            if len(seg.data) + self.rx_used() > RX_BUFFER_SIZE:
                return False
            self._consume(seg.data, seg.fin)
            while self.rcv_nxt in self.ooo:
                data, fin = self.ooo.pop(self.rcv_nxt)
                self._consume(data, fin)
            self._refresh_state()
            if self.rx_buf:
                self.deliver(bytes(self.rx_buf))
                self.rx_buf.clear()
            return True
        if off < RX_BUFFER_SIZE:                  # впереди: запоминаем
            key = self.rcv_nxt + off
            if key not in self.ooo and len(seg.data) + self.rx_used() <= RX_BUFFER_SIZE:
                self.ooo[key] = (seg.data, seg.fin)
            return False
        return False                              # старый дубликат

    # Настя — добавление очередной порции данных в буфер
    def _consume(self, data: bytes, fin: bool):
        self.rx_buf.extend(data)
        self.rcv_nxt += len(data)
        if fin:
            self.peer_fin = True

    # ---------------- завершение ----------------
    # Дима — проверка условий закрытия
    def _maybe_close(self):
        """Обе стороны передали по 128 байт и подтвердили последний сегмент."""
        if self.fin_acked and self.peer_fin:
            self.last_ack = self.sn_wire(), self.an_wire()
            self._close()

    # Дима — завершение обмена и очистка состояния
    def _close(self, deliver_rest=True):
        if deliver_rest and self.rx_buf:
            self.deliver(bytes(self.rx_buf))
        self.state = 'CLOSED'
        self.snd_una = self.snd_nxt
        self._reset_connection()

    # Дима — прерывание попытки соединения
    def _abort(self):
        data, chars = bytes(self.tx_buf), self.tx_chars
        pending = bool(self.tx_buf) and not self.reported_bytes
        established = self.established
        self.note('Соединение разорвано: нет ответа')
        self._close(deliver_rest=False)
        if pending:
            self.on_abort(data, chars, established)
# ==== TCP END


# ============================================================
# ОСНОВНОЕ ПРИЛОЖЕНИЕ
# ============================================================

# Дима — подсчёт символов UTF-8 по начальным байтам
def count_chars(data: bytes) -> int:
    # У каждого символа UTF-8 ровно один байт с префиксом, отличным от 10.
    return sum(byte & 0xC0 != 0x80 for byte in data)


class ComPortApp(QMainWindow):
    def __init__(self):
        super().__init__()
        self.serial = serial.Serial()
        self.reader_thread = None

        # --- ЛР4 (CSMA/CD) без изменений ---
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

        # --- ЛР6 (TCP) ---
        # Введённые символы ждут здесь, пока не наберётся сегмент 16 байт.
        self.app_in = bytearray()
        self.seg_log = []              # все переданные сегменты (накапливаются)
        self.tcp_frame_lines = []      # строки отправленных кадров
        self.tcp_note = ''
        self.tcp_view_dirty = False
        self.tcp_block_until = 0
        # Дима — подключение TCP-процесса к приложению
        self.tcp = TcpConnection(
            send_segment=self.tcp_send_segment,
            deliver=self.tcp_deliver,
            tx_done=self.tcp_tx_done,
            on_abort=self.tcp_aborted,
            note=self.tcp_set_note,
            fetch_data=self.tcp_fetch,
        )
        self.tcp_timer = QTimer(self)
        self.tcp_timer.setInterval(20)
        self.tcp_timer.timeout.connect(self.tcp_poll)
        self.init_ui()
        self.base_title = self.windowTitle()
        self.demo_seed = None
        self.nondet_checkbox.setToolTip("Правая кнопка мыши — выбор сценария проверки")
        self.nondet_checkbox.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.nondet_checkbox.customContextMenuRequested.connect(self.channel_menu)
        self.nondet_checkbox.toggled.connect(self.channel_toggle)

    def channel_toggle(self, enabled):
        if not enabled and self.demo_seed is not None:
            self.set_channel_mode(None)

    # Влад — воспроизводимая проверка канала в том же приложении.
    def channel_menu(self, pos):
        menu = QMenu(self)
        for label, seed in (("Случайный режим", None), ("Демо потери", 37),
                            ("Демо перестановки", 3)):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(self.demo_seed == seed)
            action.setEnabled(seed is None or self.tcp.state == 'CLOSED')
            action.triggered.connect(lambda checked, s=seed: self.set_channel_mode(s))
        menu.exec(self.nondet_checkbox.mapToGlobal(pos))
        menu.deleteLater()

    def set_channel_mode(self, seed):
        self.demo_seed = seed
        self.tcp.channel_rng = random if seed is None else random.Random(seed)
        if seed is None:
            self.setWindowTitle(self.base_title)
        else:
            self.nondet_checkbox.setChecked(True)
            self.demo_title = f'ДЕМО {"потери" if seed == 37 else "перестановки"} (seed {seed})'
            self.setWindowTitle(self.demo_title)

    # Саша Баяк — элементы управления TCP и журнал сегментов
    def init_ui(self):
        self.setWindowTitle("COM-порт Мессенджер_6")
        self.resize(560, 480)
        self.setStyleSheet("QWidget { font-size: 14px; }")

        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        layout = QVBoxLayout(central_widget)

        control_group = QGroupBox("Окно управления")
        ctrl_layout = QGridLayout()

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

        self.error_checkbox = QCheckBox("Эмуляция ошибок (10%)")
        self.error_checkbox.setChecked(False)

        self.csma_checkbox = QCheckBox("CSMA/CD")
        self.csma_checkbox.setToolTip("Эмуляция доступа к моноканалу")
        self.csma_checkbox.setAutoFillBackground(True)

        # Саша Баяк — переключатели TCP и недетерминированности СПД
        # ЛР6: разрешение/запрещение TCP и эмуляции недетерминированности СПД.
        self.tcp_checkbox = QCheckBox("TCP (Fast Retransmit)")
        self.tcp_checkbox.setChecked(False)
        self.tcp_checkbox.toggled.connect(self.on_tcp_toggled)
        self.nondet_checkbox = QCheckBox("Недетерминированность СПД")
        self.nondet_checkbox.setChecked(False)
        self.nondet_checkbox.setEnabled(False)   # доступна только при включённом TCP

        ctrl_layout.addWidget(QLabel("COM-порт:"), 0, 0)
        ctrl_layout.addWidget(self.port_combo, 0, 1)
        ctrl_layout.addWidget(QLabel("Скорость:"), 0, 2)
        ctrl_layout.addWidget(self.baudrate_combo, 0, 3)
        ctrl_layout.addWidget(self.error_checkbox, 0, 4)
        ctrl_layout.addWidget(self.tcp_checkbox, 1, 0, 1, 2)
        ctrl_layout.addWidget(self.nondet_checkbox, 1, 2, 1, 3)
        control_group.setLayout(ctrl_layout)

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

        # Информация о соединении в динамике (видна только при включённом TCP).
        # Саша Баяк — отдельная область вывода сегментов
        self.tcp_seg_caption = QLabel("Сегменты (SN,AN,SYN,ACK,FIN):")
        self.tcp_seg_view = QTextEdit()
        self.tcp_seg_view.setReadOnly(True)
        self.tcp_seg_view.setMaximumHeight(110)
        for widget in (self.tcp_seg_caption, self.tcp_seg_view):
            status_layout.addWidget(widget)
            widget.setVisible(False)

        status_group.setLayout(status_layout)
        layout.addWidget(status_group)

        self.frame_state.setPlainText(
            "Флаг Тип_кадра Номер_кадра Данные "
            "Контрольная_сумма FCS"
        )

    # ========================================================
    # УПРАВЛЕНИЕ COM-ПОРТОМ
    # ========================================================

    def update_ports(self):
        self.port_combo.clear()
        self.port_combo.addItem('')
        ports = {port.device for port in serial.tools.list_ports.comports()}
        if sys.platform == 'win32':
            # Драйверы виртуальных портов могут регистрировать имена только здесь.
            import winreg

            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'HARDWARE\DEVICEMAP\SERIALCOMM') as key:
                    for index in range(winreg.QueryInfoKey(key)[1]):
                        _, name, kind = winreg.EnumValue(key, index)
                        if kind == winreg.REG_SZ and name:
                            ports.add(name)
            except OSError:
                pass
        self.port_combo.addItems(sorted(ports))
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

            # Windows требует путь устройства для имён вроде CNCA0 у com0com.
            if sys.platform == 'win32' and not port_name.startswith('\\\\.\\'):
                port_name = '\\\\.\\' + port_name
            self.serial.port = port_name
            self.serial.baudrate = self.get_baudrate()
            self.serial.parity = serial.PARITY_NONE
            self.serial.stopbits = serial.STOPBITS_ONE
            self.serial.bytesize = serial.EIGHTBITS
            self.serial.timeout = 0.1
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
            self.tcp_full_reset()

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
    # ПЕРЕДАЧА ДАННЫХ (ЛР3/ЛР4)
    # ========================================================

    # Дима — обработка ввода в режиме TCP
    def send_data(self, char: str):
        if not self.serial.is_open:
            self.show_error('Сначала выберите COM-порт.')
            return
        try:
            encoded = char.encode('utf-8')
        except UnicodeEncodeError as exc:
            self.show_error(f'Ошибка передачи: {exc}')
            return

        # ЛР6: при включённом TCP символы копятся до сегмента в 16 байт,
        # дальше работает TCP-процесс (tcp_poll).
        if self.tcp_checkbox.isChecked():
            self.app_in.extend(encoded)
            return

        self.tx_buffer.extend(encoded)
        while len(self.tx_buffer) >= MAX_DATA_SIZE:
            block = bytes(self.tx_buffer[:MAX_DATA_SIZE])
            del self.tx_buffer[:MAX_DATA_SIZE]
            self.tx_queue.append((block, count_chars(block)))
        if self.tx_queue and not self.tx_wire and not self.tx_timer.isActive():
            self.tx_timer.start(0)

    def transmit_next(self):
        if not self.serial.is_open:
            return
        try:
            if self.tx_wire:
                self.transmit_csma_byte()
            elif self.tx_queue:
                self.start_frame(*self.tx_queue.popleft())
        except Exception as exc:
            self.finish_frame(f'Ошибка передачи кадра: {exc}')

    def start_frame(self, data: bytes, chars_in_frame: int):
        frame = Frame(data)
        body_bits = bytes_to_bits(frame.body_bytes())
        stuffed_bits, logical_to_raw = bit_stuff_with_map(body_bits)
        errored_bits = stuffed_bits
        error_raw_position = None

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
        offset = 0
        while offset < len(data):
            written = self.serial.write(data[offset:])
            if written is None or written <= 0:
                raise IOError(f'COM-порт не передал оставшиеся {len(data) - offset} байт.')
            offset += written
        self.serial.flush()

    def wire_time_ms(self, byte_count: int) -> int:
        return ceil(1000 * UART_BITS_PER_BYTE * byte_count / self.serial.baudrate)

    def transmit_csma_byte(self):
        if self.is_frame_transmission_finished():
            self.finish_frame()
            return

        if self.tx_phase == 'listen':
            if self.is_channel_busy():
                self.wait_for_channel()
                return
            self.start_byte_transmission()
            return

        if self.tx_phase == 'detect':
            if not self.is_collision_detected():
                self.complete_byte_transmission()
                return
            self.send_jam_signal()
            return

        if self.tx_phase == 'jam':
            self.increment_byte_attempts()
            if self.is_byte_attempt_limit_reached():
                self.finish_frame(
                    f'Не удалось передать кадр: {MAX_BYTE_ATTEMPTS} '
                    'коллизий при передаче одного байта.'
                )
                return
            self.wait_random_backoff()

    def is_frame_transmission_finished(self) -> bool:
        return self.tx_byte_index == len(self.tx_wire)

    def reset_byte_attempts(self):
        self.tx_byte_attempts = 0

    def is_byte_attempt_limit_reached(self) -> bool:
        return self.tx_byte_attempts >= MAX_BYTE_ATTEMPTS

    def calculate_slot_time(self) -> int:
        return max(MIN_SLOT_MS, self.wire_time_ms(len(JAM_SIGNAL) + 1))

    def is_channel_busy(self) -> bool:
        return random.random() < CHANNEL_BUSY_PROBABILITY

    def wait_for_channel(self):
        self.tx_timer.start(self.calculate_slot_time())

    def start_byte_transmission(self):
        self.tx_phase = 'detect'
        self.tx_timer.start(self.wire_time_ms(1))

    def is_collision_detected(self) -> bool:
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
        k = min(self.tx_byte_attempts, BACKOFF_EXPONENT_LIMIT)
        return random.randrange(2 ** k) * slot_ms

    def wait_random_backoff(self):
        delay_ms = self.calculate_backoff_delay(self.calculate_slot_time())
        self.tx_phase = 'listen'
        self.tx_timer.start(delay_ms)

    def complete_byte_transmission(self):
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
        if error is None:
            self.tx_count += self.tx_frame_chars
            self.status_label.setText(f'Передано символов: {self.tx_count}')
        else:
            self.show_error(error)
        self.update_baudrate()
        if self.tx_queue and self.serial.is_open:
            self.tx_timer.start(0)

    # ========================================================
    # ОТОБРАЖЕНИЕ КАДРА (ЛР3/ЛР4)
    # ========================================================

    def show_last_frame(self, frame, before_bits, stuffed_bits,
                        errored_bits, error_raw_position=None):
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
            if logical_start is None:
                before_values.append(bits_html(bits))
                after_values.append(bits_html(bits))
                error_values.append(bits_html(bits))
                continue

            before_values.append(bits_html(bits))

            raw_start = logical_to_raw[logical_start]
            if logical_end < len(logical_to_raw):
                raw_end = logical_to_raw[logical_end]
            else:
                raw_end = len(stuffed_bits)

            stuffed_field = stuffed_bits[raw_start:raw_end]

            inserted_in_field = [
                position - raw_start
                for position in inserted_raw_positions
                if raw_start <= position < raw_end
            ]
            after_values.append(
                bits_html(stuffed_field, inserted_in_field, group_bytes=True)
            )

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
    # ЛР6: TCP — ИНТЕРФЕЙС, БУФЕРЫ, ЭМУЛЯЦИЯ СПД
    # ========================================================

    # Саша Баяк — переключение режима и взаимная блокировка флажков
    def on_tcp_toggled(self, enabled: bool):
        # TCP включён: эмуляция ошибок и CSMA/CD (ЛР3, ЛР4) запрещены.
        if enabled:
            self.error_checkbox.setChecked(False)
            self.csma_checkbox.setChecked(False)
        self.error_checkbox.setEnabled(not enabled)
        self.csma_checkbox.setEnabled(not enabled)
        # Недетерминированность СПД имеет смысл только внутри TCP.
        self.nondet_checkbox.setEnabled(enabled)
        if not enabled:
            self.nondet_checkbox.setChecked(False)
        for widget in (self.tcp_seg_caption, self.tcp_seg_view):
            widget.setVisible(enabled)
        self.tcp_full_reset()
        if enabled:
            self.tcp_timer.start()
            self.tcp_view_dirty = True
            self.refresh_tcp_views()
        else:
            self.tcp_timer.stop()
            self.frame_state.setPlainText(
                "Флаг Тип_кадра Номер_кадра Данные "
                "Контрольная_сумма FCS"
            )

    # Дима — сброс соединения и очереди при смене режима
    def tcp_full_reset(self):
        self.tcp.hard_reset()
        if hasattr(self, 'base_title'):
            self.set_channel_mode(None)
        self.rx_decoder.reset()
        self.app_in.clear()
        self.seg_log.clear()
        self.tcp_frame_lines.clear()
        self.tcp_note = ''
        self.tcp_view_dirty = True
        self.tcp_block_until = 0

    # Саша Баяк — сохранение сообщения о событии TCP
    def tcp_set_note(self, text: str):
        self.tcp_note = text
        if self.demo_seed is not None and text.startswith('Fast Retransmit'):
            self.setWindowTitle(f'{self.demo_title} — {text}')

    # Настя — расчёт тайм-аута рукопожатия по скорости порта
    def tcp_timing(self):
        # Скорость порта определяет только тайм-аут рукопожатия.
        frame_ms = self.wire_time_ms(TCP_FRAME_BYTES)
        rtt = 2 * frame_ms + 100
        self.tcp.handshake_rto_ms = 4 * rtt

    # Дима — запуск обмена и вызов TCP-процесса
    def tcp_poll(self):
        """Тик TCP-процесса: открытие соединения, таймеры, обновление окон."""
        if not self.tcp_checkbox.isChecked() or not self.serial.is_open:
            return
        try:
            now = time.monotonic() * 1000
            self.tcp_timing()
            tcp = self.tcp
            # Влад — освобождение удержанного сегмента при отключении эмуляции
            if tcp.held is not None and not self.nondet_checkbox.isChecked():
                # Отключение эмуляции сразу освобождает одиночный сегмент.
                seg, tcp.held = tcp.held, None
                tcp._transmit(seg, False)
            if (len(self.app_in) >= MSS and tcp.state == 'CLOSED'
                    and now >= self.tcp_block_until):
                # Первым данные появились у нас — мы клиент, открываем соединение.
                block = bytes(self.app_in[:MSS])
                del self.app_in[:MSS]
                tcp.open_active(block, count_chars(block), now)
            tcp.poll(now)
        except Exception as exc:
            self.show_error(f'Ошибка TCP: {exc}')
        self.refresh_tcp_views()

    # Настя — извлечение 16 байт из очереди приложения
    def tcp_fetch(self):
        """Забираем один готовый сегмент из очереди приложения."""
        if len(self.app_in) < MSS:
            return None
        block = bytes(self.app_in[:MSS])
        del self.app_in[:MSS]
        return block, count_chars(block)

    # Дима — обновление числа подтверждённых символов
    def tcp_tx_done(self, chars: int):
        self.tx_count += chars
        self.status_label.setText(f'Передано символов: {self.tx_count}')

    # Дима — возврат данных в очередь после неудачного подключения
    def tcp_aborted(self, data: bytes, chars: int, established: bool):
        if not established:
            # Соединение не открылось: возвращаем данные и пробуем позже.
            self.app_in[:0] = data
            self.tcp_block_until = time.monotonic() * 1000 + 3000

    # Настя — вывод принятых по порядку данных
    def tcp_deliver(self, data: bytes):
        text = self.rx_decoder.decode(data, final=False)
        if text:
            self.output_field.moveCursor(QTextCursor.MoveOperation.End)
            self.output_field.insertPlainText(text)
            self.output_field.ensureCursorVisible()

    # Влад — вызов эмулятора после формирования кадра
    def tcp_send_segment(self, seg, retransmit: bool):
        """Сегмент -> кадр -> FCS -> стаффинг -> эмуляция СПД -> порт."""
        body, wire = self.encode_segment(seg)
        self.emulate_channel_and_transmit(seg, body, wire, retransmit)

    # Саша Зелень — запись заголовка TCP в резервные байты кадра
    @staticmethod
    def encode_segment(seg):
        frame = Frame(seg.data)
        frame.reserved = bytes([
            seg.sn, seg.an, seg.flags_byte(), len(seg.data)
        ]) + bytes(RESERVED_SIZE - 4)
        body = frame.body_bytes()
        stuffed_bits, _ = bit_stuff_with_map(bytes_to_bits(body))
        return body, FRAME_FLAG + bits_to_bytes(stuffed_bits)

    # Влад — эмуляция перестановки перед отправкой в порт
    def emulate_channel_and_transmit(self, seg, body, wire, retransmit):
        """Перестановка перед записью в COM. За ход уходит только один кадр."""
        tcp = self.tcp
        enabled = self.nondet_checkbox.isChecked()
        if self.demo_seed is not None:
            # В демо рукопожатие и первые 16 байт проходят без помех.
            if seg.syn:
                self.set_channel_mode(self.demo_seed)
            enabled = enabled and bool(seg.data) and seg.abs > 1
        rng = tcp.channel_rng
        if (enabled and seg.data and not seg.fin and not retransmit
                and len(tcp.unacked) == 1 and rng.random() < TCP_REORDERING_PROBABILITY):
            if not tcp._can_send_new():
                tcp.held = seg
                tcp.my_turn = True
                tcp.rto_at = None
                return
            seg = tcp.swap_with_next(seg)
            body, wire = self.encode_segment(seg)
        if tcp.ahead is seg:
            self.tcp_note = f'СПД: перестановка SN={tcp.pending[-1].sn:08b} и {seg.sn:08b}'

        # Настя — управление таймером при отключённой эмуляции
        # При ручном вводе без эмуляции не ограничиваем время ответа.
        # Подтверждение FIN может потеряться на другой станции.
        if seg.data and not enabled and not seg.fin:
            tcp.rto_at = None
        # Саша Баяк — запись сегмента и кадра в журнал
        self.seg_log.append(seg.log_text())
        self.add_tcp_frame_line(body)
        # Влад — проверка потери и запись кадра в COM-порт
        if enabled and rng.random() < TCP_LOSS_PROBABILITY:
            self.tcp_note = f'СПД: потеря SN={seg.sn:08b}'
            tcp.on_channel_drop(seg, retransmit)
            return
        try:
            self.write_bytes(wire)
        except Exception as exc:
            self.show_error(f'Ошибка передачи: {exc}')

    # Саша Баяк — формирование строки кадра
    def add_tcp_frame_line(self, body: bytes):
        fields = [
            bits_html(FLAG_BITS),
            bits_html(bytes_to_bits(body[TYPE_OFFSET:TYPE_OFFSET + 1])),
            bits_html(bytes_to_bits(body[NUMBER_OFFSET:NUMBER_OFFSET + 1])),
            bits_html(bytes_to_bits(body[DATA_OFFSET:DATA_END])),
            bits_html(bytes_to_bits(body[CHECKSUM_OFFSET:CHECKSUM_OFFSET + 1])),
            bits_html(bytes_to_bits(body[FCS_OFFSET:FCS_OFFSET + FCS_SIZE])),
        ]
        self.tcp_frame_lines.append(' '.join(fields).replace(' ', '&nbsp;'))
        del self.tcp_frame_lines[:-60]
        self.tcp_view_dirty = True

    # Саша Баяк — обновление журнала сегментов и окна кадров
    def refresh_tcp_views(self):
        if self.tcp_view_dirty:
            self.tcp_view_dirty = False
            self.tcp_seg_view.setPlainText(' '.join(self.seg_log))
            self.tcp_seg_view.moveCursor(QTextCursor.MoveOperation.End)
            header = ('Флаг Тип_кадра Номер_кадра Данные '
                      'Контрольная_сумма FCS').replace(' ', '&nbsp;')
            self.frame_state.setHtml(
                f'<div>{header}<br>' + '<br>'.join(self.tcp_frame_lines) + '</div>'
            )
            self.frame_state.moveCursor(QTextCursor.MoveOperation.End)

    # ========================================================
    # ПРИЁМ ДАННЫХ
    # ========================================================

    def report_receive_error(self, message: str):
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
                self.rx_buffer.clear()
                self.receiving_frame = False
                self.rx_decoder.reset()

        end = len(self.rx_wire)
        for size in range(len(JAM_SIGNAL) - 1, 0, -1):
            if self.rx_wire.endswith(JAM_SIGNAL[:size]):
                end -= size
                break
        self.receive_frame_bytes(self.rx_wire[:end])
        del self.rx_wire[:end]

    # Саша Зелень — разбор заголовка TCP после проверки FCS
    def tcp_on_frame(self, corrected_data: bytes, reserved: bytes):
        """Кадр разобран (FCS проверен) -> заголовок TCP -> TCP-процесс."""
        sn, an = reserved[RES_SN], reserved[RES_AN]
        flags, length = reserved[RES_FLAGS], reserved[RES_LEN]
        if length > MSS or (flags == 0 and length == 0):
            return          # не сегмент TCP
        seg = Segment(
            sn=sn, an=an,
            syn=bool(flags & FLAG_SYN), ack=bool(flags & FLAG_ACK),
            fin=bool(flags & FLAG_FIN), data=corrected_data[:length],
        )
        self.tcp.on_segment(seg, time.monotonic() * 1000)
        self.refresh_tcp_views()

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
                    if not self.tcp_checkbox.isChecked():
                        self.rx_decoder.reset()
                    continue

                self.rx_error_reported = False

                # ЛР6: при включённом TCP кадр отдаётся TCP-процессу
                # (буферизация приёма — внутри TcpConnection, после разбора кадров).
                if self.tcp_checkbox.isChecked():
                    self.tcp_on_frame(
                        corrected_data,
                        body[RESERVED_OFFSET:RESERVED_OFFSET + RESERVED_SIZE])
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
        self.tcp_timer.stop()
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
