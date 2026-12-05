from __future__ import annotations
import zlib
from copy import copy
from typing import overload, Callable, Iterator, Iterable
from functools import cached_property
from dataclasses import dataclass


# 全局变量
TOLERANCE = 1.5      # 用于识别q/Q的裁剪区域与单元格是否一致时的容许误差
MERGE_GAP = 0.05   # 用于清洗表格边框之间的细小间隙
LINE_MIN_SPAN = 5.0       # 黑色网格中识别表格线所需的最小长边
LINE_EDGE_TOLERANCE = 2.0 # 单元格边与逻辑表格线中心的最大对齐误差

# =======================  解析器类  =======================

class BaseParser:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    def skip_eol(self):
        """
        跳过游标后恰一个行结束符: \\r\\n / \\r / \\n  
        对非法行结束符 LF CR 报错
        """
        if self.data[self.pos:self.pos + 2] == b'\n\r':
            raise ValueError(rf"Illegal EOL \n\r found")
        elif self.data[self.pos:self.pos + 2] == b'\r\n':
            self.pos += 2          # CRLF 
            return
        if self.data[self.pos] in b'\n\r':
            self.pos += 1          # 单独的 CR 或 LF

    def skip_whitespace(self):
        """跳过空白字符"""
        while self.pos < len(self.data) and self.data[self.pos] in b'\x00 \t\n\r\f':
            self.pos += 1

    def _to_number(self, b: bytes):
        """将数字字节串转为 float 对象"""
        if b'.' in b:
            return float(b)
        return int(b)

    def read_number(self) -> int | float:
        """扫描一个数字字节串, 可能包含符号和小数点"""
        start = self.pos
        if self.pos < len(self.data) and self.data[self.pos] in b'+-':
            self.pos += 1
        while self.pos < len(self.data) and self.data[self.pos] in b'0123456789.':
            self.pos += 1
        return self._to_number(self.data[start:self.pos])

    def read_hexstr(self):
        """
        读取 <hex> 十六进制字符串, 见于 /ID[<......>], [<...>] TJ 指令中
        返回内部 bytes
        """
        assert self.data[self.pos] == ord('<')
        self.pos += 1
        start = self.pos
        while self.pos < len(self.data) and self.data[self.pos] != ord('>'):
            self.pos += 1
        inner = self.data[start:self.pos]
        if self.pos < len(self.data):
            self.pos += 1  # 跳过 '>'
        return inner

    def read_string(self) -> bytes :
        r"""
        读出括号内的内容, 带有转移字符的处理, 应用场景为
        1. 指令 /Lang, /Author, /CreationDate 等等的值
        2. 内容流中的 TJ 指令的文本内容, 例如 [(\\(5)] 中提取出 b'(5'
        """
        assert self.data[self.pos] == ord('(')
        self.pos += 1

        result = bytearray()
        while self.pos < len(self.data):
            ch = self.data[self.pos]
            if ch == ord('\\'):
                # 转义字符情形, 读取下一个被转义的内容
                self.pos += 1
                assert self.data[self.pos] in b'\\()'  
                # 似乎没有除了这些之外的情形
                # 注意: 标准中似乎允许使用 [(ab(cd))] TJ 直接输出 ab(cd) , 但是没有观察到这种情况

                result.append(self.data[self.pos])
            elif ch == ord('('):
                raise ValueError(f"Unexpected '(', it was supported to be '\\(', at pos={self.pos}")
            elif ch == ord(')'):
                break
            else:
                result.append(ch)

            self.pos += 1

        assert self.data[self.pos] == ord(')')
        self.pos += 1
        return bytes(result)

    def read_name(self) -> bytes:
        """
        读取指令或者操作符, 主要应用场景:
        1. 用于读取 /Name, 返回 Name 的 bytes 对象, 兼具读取 /Name/Value 中 Value 的功能
        2. 用于读取内容流中的单个指令, 如 re , begincmap
        """
        if self.data[self.pos] == ord('/'):
            # /Name 的情形
            self.pos += 1
        start = self.pos 

        # 名称结束符：空白、分隔符
        self.pos += 1
        while self.pos < len(self.data) and self.data[self.pos] not in b' \t\n\r\f()<>[]{}/%':
            self.pos += 1
        return self.data[start:self.pos]


class DictParser(BaseParser):
    """
    解析字典 <<...>>, 使用于
    1. pdf 的 Obj 的头部中的 <<...>>
    2. 结构树节点, 其本身就是一个 <<...>>
    3. 内容流的 /P <<...>> BDC...EMC 中的 <<...>>
    """
    def __init__(self, data):
        super().__init__(data)

    def parse_number_or_ref(self):
        """
        根据周边位置判断解析策略, 解析出数字或引用 (a b R)\n
        如果为单个数字则解析数字, 例如b' 1196 /'则解析出 1196\n
        如果为 1 0 R 的模式则解析出元组(1,0,'R')\n
        解析完成后自动移动光标位置 
        """
        assert self.data[self.pos] in b'+-.0123456789'
        a = self.read_number()
        saved_pos = self.pos
        self.skip_whitespace()
        # 尝试匹配引用：第二个数字 + R
        if self.pos < len(self.data) and self.data[self.pos] in b'+-.0123456789':
            b = self.read_number()
            self.skip_whitespace()
            if self.pos < len(self.data) and self.data[self.pos] == ord('R'):
                # R 后面应当是空白或换行符或者列表结束
                assert self.data[self.pos + 1] in b' \t\n\r\f/>]'
                self.pos += 1  # 跳过 R
                    
                return (a, b, 'R')
        # 不是引用，退回
        self.pos = saved_pos
        return a

    def parse_array(self):
        """
        解析数组[......], 根据内容返回数字、元组、列表或原始 bytes\n
        包括以下几种类型的数组
        1. (0,0,800,400), 见于 /MediaBox 这样的恰有四个数的指令中
        2. [(1,0,'R'),(4,0,'R')], 见于 /Kids 这样的指令中
        3. 4, 见于 /K 指令中
        4. [b'1234',b'5678'], 见于 ID 指令, bfrange 等位置中
        """
        assert self.data[self.pos] == ord('[')
        self.pos += 1  # 跳过 '['
        
        # 找到 '[]' 的起点和终点
        start = self.pos
        end = self.data.find(b']',start)

        # 解析内部元素
        elements = []

        while self.pos < end:
            self.skip_whitespace()
            if self.pos >= end:
                break
            elements.append(self.parse_value())

        if self.data[self.pos] == ord(']'):
            self.pos += 1

        # 根据规则判断返回形式
        def is_number(v): return isinstance(v, (int, float))
        def is_ref(v): return isinstance(v, tuple) and len(v) == 3 and v[2] == 'R'

        if len(elements) == 1 and is_number(elements[0]):
            return elements[0]
        if len(elements) == 4 and all(is_number(e) for e in elements):
            return tuple(elements)
        if elements and all(is_ref(e) for e in elements):
            return elements
        # 其他情况：原样返回内部 bytes
        return elements

    def parse_value(self):
        """
        读取一个值，返回 (值, 类型取决于内容) 并将 pos 移动到值结束之后\n
        处理以下情形
        1. '/'开头的值: /Name /Value 中的 Value
        2. 单个数字: 如 /Length 1109 中的1109,
        3. 对象引用: 如 /F1 1 0 R 这样的指令
        4. bool 值: 见于 /Marked 等指令中
        5. (...)中的内容, 见于 /Author 等指令
        6. [...]中的内容, 见于 /Kids 等指令
        7. <...>中的内容, 如 /ID 指令的[<...><...>]
        8. <<...>>中的内容(子字典), 见于 /Resources 等指令
        """
        self.skip_whitespace()
        if self.pos >= len(self.data):
            return None
        
        ch = self.data[self.pos]
        if ch == ord('/'):
            return self.read_name()
        elif ch == ord('('):
            return self.read_string()
        elif ch == ord('['):
            parsed_array =  self.parse_array()

            return parsed_array
        elif ch == ord('<'):
            if self.pos + 1 < len(self.data) and self.data[self.pos + 1] == ord('<'):
                # 嵌套字典 <<...>>
                return self.parse_dict()
            else:
                # 十六进制字符串
                return self.read_hexstr()
        elif ch == ord('t'):
            if self.data[self.pos:self.pos + 4] == b'true':
                self.pos += 4
                return True
            raise ValueError("Expected 'true'")
        elif ch == ord('f'):
            if self.data[self.pos:self.pos + 5] == b'false':
                self.pos += 5
                return False
            raise ValueError("Expected 'false'")
        elif ch in b'+-.0123456789':
            return self.parse_number_or_ref()
        else:
            raise ValueError(f"Unexpected byte {chr(ch)!r} at position {self.pos}")

    def parse_dict(self):
        """ 解析 <<...>> 字典，返回 dict, pos 应指向 '<<' """
        assert self.data[self.pos:self.pos + 2] == b'<<'
        self.pos += 2
        result = {}
        while True:
            self.skip_whitespace()
            if self.pos >= len(self.data):
                break
            if self.data[self.pos:self.pos + 2] == b'>>':
                self.pos += 2
                break
            # 键必须是名称
            if self.data[self.pos] != ord('/'):
                raise ValueError("Expected '/' for key")
            key = self.read_name()
            self.skip_whitespace()
            value = self.parse_value()
            result[key] = value
        return result        

class ObjStmParser(BaseParser):
    r"""解析 /Type 为 /ObjStm 的内容流"""
    def __init__(self, data: bytes):
        """
        :param data: 已经解压的内容流二进制数据
        """
        super().__init__(data)

        self.offset_map = self.get_offset_map()   # obj_id -> (start, end)
        self.obj_map: dict[int, PDFObj] = {}

    def get_offset_map(self) -> dict[int, tuple[int, int]]:
        """解析偏移表，返回 {obj_id: (start, end)}，区间为 self.data 的索引范围"""
        self.pos = 0
        pairs = []
        # 读取所有 (对象编号, 偏移量) 对，直到遇到非数字内容
        while True:
            self.skip_whitespace()
            if self.pos >= len(self.data) or self.data[self.pos] not in b'0123456789':
                break
            obj_id = self.read_number()
            self.skip_whitespace()
            offset = self.read_number()
            pairs.append((obj_id, offset))

        # 对象数据开始的基础位置
        self.skip_whitespace()
        base = self.pos

        # 按偏移量排序，确保顺序处理
        pairs.sort(key=lambda x: x[1])

        offset_map = {}
        for i, (obj_id, offset) in enumerate(pairs):
            start = base + offset
            # 下一个对象的起始位置即当前对象的结束位置，最后一个对象到数据末尾
            if i + 1 < len(pairs):
                end = base + pairs[i+1][1]
            else:
                end = len(self.data)
            offset_map[obj_id] = (start, end)
        return offset_map

    def parse_obj(self, id: int) -> PDFObj | None:
        """按需解析并缓存单个对象，返回 PDFObj 或 None"""
        if id in self.obj_map:
            return self.obj_map[id]
        if id not in self.offset_map:
            return None
        start, end = self.offset_map[id]
        obj_bytes = self.data[start:end]
        obj = PDFObj(obj_bytes, id)
        self.obj_map[id] = obj
        return obj

    def parse(self) -> dict[int, PDFObj]:
        """解析全部对象并缓存，返回 {obj_id: PDFObj} 字典"""
        for obj_id in self.offset_map:
            self.parse_obj(obj_id)
        return self.obj_map


class CMapParser(DictParser):
    """解析CMap流对象的内容流"""
    def __init__(self, data):
        """
        :param data: 已经解压的内容流二进制数据
        """
        super().__init__(data)

        self._cmap: dict[int, int] | None = None
        self._info: dict = {}

    def parse_codespacerange(self, n: int):
        """解析 begincodespacerange...endcodespacerange, 断言编码空间为 0000~FFFF"""
        for _ in range(n):
            self.skip_whitespace()
            start = self.read_hexstr()
            self.skip_whitespace()
            end = self.read_hexstr()
            assert start == b'0000' and end == b'FFFF'
        self.skip_whitespace()
        w = self.read_name()
        assert w == b'endcodespacerange'

    def parse_bfchar(self, cmap: dict[int, str], n: int):
        """解析 beginbfchar...endbfchar, 将 n 对映射加入 cmap"""
        for _ in range(n):
            self.skip_whitespace()
            src = self.read_hexstr()
            self.skip_whitespace()
            dst = self.read_hexstr()
            cmap[int(src, 16)] = bytes.fromhex(dst).decode('utf-16be')
        self.skip_whitespace()
        w = self.read_name()
        assert w == b'endbfchar'

    def parse_bfrange(self, cmap: dict[int, str], n: int):
        """解析 beginbfrange...endbfrange, 将 n 个范围的映射加入 cmap"""
        for _ in range(n):
            self.skip_whitespace()
            src_start = self.read_hexstr()
            self.skip_whitespace()
            src_end = self.read_hexstr()
            self.skip_whitespace()

            s = int(src_start, 16)
            e = int(src_end, 16)
            if self.data[self.pos] == ord('<'):
                dst_start = self.read_hexstr()
                d = int(dst_start, 16)

                # 根据 UTF-16BE 编码特征, 不可能产生进位
                width = ((len(hex(d)) + 1 ) // 4) * 4
                for i in range(e - s + 1):
                    cmap[s + i] = bytes.fromhex(format(d+i,f"0{width}x")).decode('utf-16be')
            elif self.data[self.pos] == ord('['):
                dst_list: list[bytes] = self.parse_array()                
                for i in range(e - s + 1):
                    cmap[s + i] = bytes.fromhex(dst_list[i]).decode('utf-16be')

        self.skip_whitespace()
        w = self.read_name()
        assert w == b'endbfrange'

    def get_cmap(self) -> dict[int, str]:
        """返回 CMap 映射表, int->str 字典，结果会被缓存"""
        if self._cmap is not None:
            return copy(self._cmap)

        self.pos = 0
        cmap: dict[int, str] = {}

        while self.pos < len(self.data):
            self.skip_whitespace()
            if self.pos >= len(self.data):
                break

            ch = self.data[self.pos]

            if ch == ord('/'):
                name = self.read_name()
                if name == b'CIDSystemInfo':
                    self.skip_whitespace()
                    info = self.parse_dict()
                    self._info = info
                    assert info.get(b'Ordering') == b'UCS'
                elif name == b'CMapType':
                    self.skip_whitespace()
                    val = self.read_number()
                    assert val == 2
                elif name == b'CMapName':
                    self.skip_whitespace()
                    cmap_name = self.read_name()
                    assert cmap_name == b'Adobe-Identity-UCS'
            elif ch in b'0123456789':
                n = self.read_number()
                self.skip_whitespace()
                w = self.read_name()
                if w == b'beginbfchar':
                    self.parse_bfchar(cmap, n)
                elif w == b'beginbfrange':
                    self.parse_bfrange(cmap, n)
                elif w == b'begincodespacerange':
                    self.parse_codespacerange(n)
                # 其他如 'dict' 直接忽略，后续 'begin' 由外层循环作为普通单词跳过
            else:
                w = self.read_name()
                if w == b'endcmap':
                    break
                # 其他单词如 begin, def, findresource, pop 等直接忽略

        self._cmap = cmap
        return cmap


class ContentParser(DictParser):
    """解析页面内容流对象的内容流"""
    def __init__(self, data: bytes):
        """
        :param data: 已经解压的内容流二进制数据
        """
        super().__init__(data)

    def parse(self):
        """遍历整个内容流一次, 提取绘制指令与标记内容块

        解析结果保存在:
        - self.rects: 使用 f* 填充的矩形列表, 将计算出指令中裁剪后的结果
        - self.lines: 使用 m l S 画出的线列表(保存时附带当时的裁剪区域)
        - self.marked_blocks: /P <<...>> BDC...EMC 标记内容块列表
        - self.artifacts: /Artifact BMC...EMC 构件块列表, 存储其中的文本
        - self.unmarked_items: 不属于页眉页脚工件、标记内容块的文本
        """
        self.pos = 0
        self.rects: list[Rect] = []
        self.lines: list[Line] = []
        self.marked_blocks: list[MarkedContentBlock] = []
        self.artifacts: list[Artifact] = []

        # 存储不属于 MarkedContentBlock 和 Artifact 块的文本
        self.unmarked_items: list[TextItem] = []

        # q/Q 与 BDC/EMC 各自成对、可以互相交错(如 q...BDC...Q...EMC),
        # 因此分别使用图形状态栈与标记内容栈进行管理
        self._gs_stack: list[_Scope] = []
        self._mc_stack: list[_Scope] = []
        self._clip: Rect | None = None
        self._line_width = 1.0
        self._cap_style = 0
        self._join_style = 0
        self._fill_color = None
        self._stroke_color = None

        # 待完成的路径
        self._pending_rect: Rect | None = None
        self._pending_line_start: tuple[float, float] | None = None
        self._pending_line: Line | None = None

        # 文本状态
        self._font: bytes | None = None
        # 文本对象栈: BT 压入新帧, ET 弹出。帧内保存 Tm 设置的基线坐标,
        # BT 时重置为 None(文本矩阵为单位矩阵), 因此 Tm 只在当前 BT...ET 内有效
        self._text_stack: list[tuple[float, float] | None] = []
        self._active_mc_block: MarkedContentBlock | None = None
        self._active_artifact: Artifact | None = None

        operands = []
        while self.pos < len(self.data):
            self.skip_whitespace()
            if self.pos >= len(self.data):
                break

            ch = self.data[self.pos]
            if ch in b'+-.0123456789':
                # 数字: 指令的操作数先入栈, 读到运算符再出栈
                operands.append(self.read_number())
            elif ch == ord('/'):
                # 名称: 可能是 /P /Artifact, 也可能是 Tf 的字体名等操作数
                operands.append(self.read_name())
            elif ch == ord('('):
                operands.append((self.read_string(), b'()'))
            elif ch == ord('<'):
                if self.data[self.pos:self.pos + 2] == b'<<':
                    operands.append(self.parse_dict())
                else:
                    operands.append((self.read_hexstr(), b'<>'))
            elif ch == ord('['):
                operands.append(self.read_text_array())
            else:
                op = self.read_name()
                self._execute(op, operands)

        return ContentStream(self.rects, self.lines, self.marked_blocks, self.artifacts, self.unmarked_items)

    def read_text_array(self) -> list:
        """
        解析 TJ 指令的数组, 以列表形式返回结果, 列表中元素格式为: 
        1. 以元组 (b'...',b'()') 表示此为 TJ 指令值中的()中的内容
        2. 以元组 (b'...',b'<>') 表示此为 TJ 指令值中的<>中的内容
        3. 以数字表示此为 TJ 指令值中的<>中的间距调整值. 

        示例 
        1. b'[(2025-)18(2026)]' 解析出 [ (b'2025-',b'()') , 18 , (b'2026',b'()')] \n
        2. b'[<119C14AA>]' 解析出 [(b'119C14AA',b'<>')]
        """
        assert self.data[self.pos] == ord('[')
        self.pos += 1
        elements = []
        while True:
            self.skip_whitespace()
            if self.pos >= len(self.data):
                break
            ch = self.data[self.pos]
            if ch == ord(']'):
                self.pos += 1
                break
            elif ch == ord('('):
                elements.append((self.read_string(), b'()'))
            elif ch == ord('<'):
                elements.append((self.read_hexstr(), b'<>'))
            elif ch in b'+-.0123456789':
                elements.append(self.read_number())
            else:
                raise ValueError(f"Unexpected byte {chr(ch)!r} in TJ array at pos={self.pos}")
        return elements

    def _nearest_mc_block(self) -> MarkedContentBlock | None:
        """返回仍在解析中的最内层 BDC 标记内容块, 没有则返回 None"""
        for frame in reversed(self._mc_stack):
            if frame.kind == 'BDC' and frame.block is not None:
                return frame.block
        return None

    def _nearest_artifact(self) -> Artifact | None:
        """返回仍在解析中的最内层 Artifact 构件块, 没有则返回 None"""
        for frame in reversed(self._mc_stack):
            if frame.kind == 'Artifact' and frame.block is not None:
                return frame.block
        return None

    def _current_items(self) -> list[TextItem]:
        """
        按照如下优先级, 返回当前文本指令应写入的 TextItem 列表:
        1. 若当前位于 Artifact 标记内容块内, 则返回该 Artifact 标记内容块的 TextItem 列表
        2. 若当前位于 MarkedContentBlock 标记内容块内, 则返回该 MarkedContentBlock 标记内容块的 TextItem 列表
        3. 若1和2均失败, 则写入 未标记的 TextItem 列表中
        """
        if self._active_artifact is not None:
            return self._active_artifact.text_items
        elif self._active_mc_block is not None:
            return self._active_mc_block.text_items
        else:
            return self.unmarked_items

    def _execute(self, op: bytes, operands: list):
        """执行内容流运算符, 操作数已按出现顺序压入 operands 栈"""
        if op == b'q':
            self._gs_stack.append(_Scope('q', clip=self._clip,
                                         line_width=self._line_width,
                                         cap_style=self._cap_style,
                                         join_style=self._join_style,
                                         fill_color=self._fill_color,
                                         stroke_color=self._stroke_color,
                                         font=self._font))
        elif op == b'Q':
            frame = self._gs_stack.pop()
            assert frame.kind == 'q'
            self._clip = frame.clip
            self._line_width = frame.line_width
            self._cap_style = frame.cap_style
            self._join_style = frame.join_style
            self._fill_color = frame.fill_color
            self._stroke_color = frame.stroke_color
            self._font = frame.font

        elif op == b'BMC':
            operands.pop()      # /Artifact 等构件名称, 不作存储
            artifact = Artifact()
            self._active_artifact = artifact
            self._mc_stack.append(_Scope('Artifact', block=artifact))

        elif op == b'BDC':
            props = operands.pop()
            name = operands.pop()
            assert name in (b'P',b'Span')
            block = MarkedContentBlock(mark_type=name, mcid=props.get(b'MCID'))
            self._active_mc_block = block
            self._mc_stack.append(_Scope('BDC', block=block))

        elif op == b'EMC':
            frame = self._mc_stack.pop()
            assert frame.kind in ('BDC', 'Artifact')
            if frame.kind == 'BDC' and frame.block is not None:
                self.marked_blocks.append(frame.block)
            elif frame.kind == 'Artifact' and frame.block is not None:
                self.artifacts.append(frame.block)
            self._active_mc_block = self._nearest_mc_block()
            self._active_artifact = self._nearest_artifact()

        elif op == b'BT':
            # 新文本对象: 文本矩阵/文本行矩阵重置为单位矩阵
            self._text_stack.append(None)

        elif op == b'ET':
            assert self._text_stack
            self._text_stack.pop()

        elif op == b'Tf':
            size = operands.pop()
            font = operands.pop()
            self._font = font

        elif op == b'Tm':
            f_ = operands.pop()
            e_ = operands.pop()
            d_ = operands.pop()
            c_ = operands.pop()
            b_ = operands.pop()
            a_ = operands.pop()
            assert (a_, b_, c_, d_) == (1, 0, 0, 1)
            assert self._text_stack
            self._text_stack[-1] = (e_, f_)

        elif op == b'TJ':
            elements = operands.pop()
            assert self._text_stack
            baseline = self._text_stack[-1]
            assert baseline is not None
            x, y = baseline

            items = self._current_items()

            # 连续同源段将合并为一个 TextItem
            groups: list[tuple[bytes, list[bytes]]] = []
            # groups 中单个元素的为 元组(来源 , 内容) 或者 间距调整数字
            # 例如 ( b'()' , b'2025-' ) 或者 ( b'<>' , b'119C103A' )
            for element in elements:
                if not isinstance(element, tuple):
                    # 为字距调整数字, 不需要
                    continue
                data, source = element
                if groups and groups[-1][0] == source:
                    # 按相同进行合并
                    # 即同为b'()'类型或者同为b'<>'类型则直接合并
                    groups[-1][1].append(data)
                else:
                    groups.append((source, [data]))

            # 翻译成对应的 TextItem 类
            for source, parts in groups:
                items.append(TextItem(self._font, x, y,
                                      b''.join(parts), parts, source, 
                                      self._clip))

        elif op == b'Tj':
            data, source = operands.pop()
            assert self._text_stack
            baseline = self._text_stack[-1]
            assert baseline is not None
            x, y = baseline
            self._current_items().append(TextItem(self._font, x, y, data, [data], source,
                                                  self._clip))

        elif op == b'Tc':
            operands.pop()
        elif op == b'Tr':
            operands.pop()

        elif op == b're':
            height = operands.pop()
            width = operands.pop()
            y = operands.pop()
            x = operands.pop()
            self._pending_rect = Rect(x, y, width, height)

        elif op == b'W*':
            assert self._pending_rect is not None
            clip = self._pending_rect
            if self._clip is None:
                self._clip = clip
            else:
                # 嵌套裁剪: 新裁剪区域与已有裁剪区域求交
                self._clip = Rect(self._clip.x1, self._clip.y1,
                                  self._clip.x2 - self._clip.x1,
                                  self._clip.y2 - self._clip.y1, clip)
            self._pending_rect = None

        elif op == b'n':
            self._pending_rect = None
            self._pending_line = None

        elif op == b'f*':
            assert self._pending_rect is not None
            pending = self._pending_rect
            rect = Rect(pending.x1, pending.y1,
                        pending.x2 - pending.x1, pending.y2 - pending.y1,
                        clip=self._clip, fill_color=self._fill_color)
            self.rects.append(rect)
            self._pending_rect = None

        elif op == b'm':
            y = operands.pop()
            x = operands.pop()
            self._pending_line_start = (x, y)
            self._pending_line = None

        elif op == b'l':
            y2 = operands.pop()
            x2 = operands.pop()
            assert self._pending_line_start is not None
            x1, y1 = self._pending_line_start
            self._pending_line = Line((x1, y1), (x2, y2),
                                      width=self._line_width,
                                      cap_style=self._cap_style,
                                      join_style=self._join_style,
                                      clip=self._clip,
                                      stroke_color=self._stroke_color)
            self._pending_line_start = None

        elif op == b'S':
            assert self._pending_line is not None
            line = self._pending_line
            self.lines.append(line)
            self._pending_line = None

        elif op == b'w':
            value = operands.pop()
            self._line_width = value
        elif op == b'J':
            value = operands.pop()
            self._cap_style = value
        elif op == b'j':
            value = operands.pop()
            self._join_style = value
        elif op == b'g':
            value = operands.pop()
            self._fill_color = value
        elif op == b'G':
            value = operands.pop()
            self._stroke_color = value
        elif op == b'rg':
            blue = operands.pop()
            green = operands.pop()
            red = operands.pop()
            self._fill_color = (red, green, blue)
        elif op == b'RG':
            blue = operands.pop()
            green = operands.pop()
            red = operands.pop()
            self._stroke_color = (red, green, blue)

        else:
            # 未出现的其它指令按设计原则无需处理, 直接忽略
            pass


# =======================  辅助类  =======================
class Line:
    @overload
    def __init__(self, x1: float, y1: float, x2: float, y2: float,
                  width: float, cap_style: int = 2, join_style: int = 1,
                  clip: Rect | None = None, stroke_color=None): ...

    @overload
    def __init__(self, p1: tuple[float, float], p2: tuple[float, float], 
                  width: float, cap_style: int = 2, join_style: int = 1,
                  clip: Rect | None = None, stroke_color=None): ...

    def __init__(self, *args, width: float, cap_style: int = 2, join_style: int = 1,
                 clip: Rect | None = None, stroke_color=None):
        if len(args) == 4:  # (x1, y1, x2, y2)
            self.x1, self.y1, self.x2, self.y2 = args
        elif len(args) == 2:  # ((x1,y1), (x2,y2))
            (self.x1, self.y1), (self.x2, self.y2) = args
        else:
            raise TypeError(f"Line() takes 2 or 4 positional arguments, but {len(args)} were given")
        
        self.width = width
        self.cap_style = cap_style
        self.join_style = join_style
        self.clip = clip    # 构造时输入的 W* 裁剪矩形, rect() 使用它计算实际占据区域
        self.stroke_color = stroke_color    # 描边色: G 的灰度值 / RG 的 (r,g,b), None 表示默认(黑)

    def rect(self) -> Rect:
        """返回该线所占据的矩形区域, 不是水平或竖直线, 或者 J 指令为 1 时报错

        构造 Line 时传入 clip(内容流 W* 指令建立的裁剪区域)的话,
        将按照裁剪区域计算实际占据区域
        """
        # 检查 cap_style 是否为 1(圆头)
        if self.cap_style == 1:
            raise ValueError("cap_style 1 (round cap) is not supported for rect() because the occupied area is not rectangular")

        half = self.width / 2

        # 竖直线：x1 == x2
        if self.x1 == self.x2:
            y_min = min(self.y1, self.y2)
            y_max = max(self.y1, self.y2)
            x_left = self.x1 - half
            x_right = self.x1 + half

            if self.cap_style == 2:   # square cap: extend along y direction
                y_min -= half
                y_max += half
            return Rect(x_left, y_min, self.width, y_max - y_min, self.clip)
        # 水平线：y1 == y2
        elif self.y1 == self.y2:
            x_min = min(self.x1, self.x2)
            x_max = max(self.x1, self.x2)
            y_top = self.y1 - half
            y_bottom = self.y1 + half

            if self.cap_style == 2:   # square cap: extend along x direction
                x_min -= half
                x_max += half
            return Rect(x_min, y_top, x_max - x_min, self.width, self.clip)
        else:
            raise ValueError("Line is neither horizontal nor vertical; cannot compute a rectangular bounding box")

class Rect:
    """用于代表表格中的单元格/W*裁剪区域/re填充矩形占据区域"""
    def __init__(self, x: float, y: float, width: float, height: float,
                 clip: "Rect | None" = None, fill_color=None):
        if clip is None:
            self.x1 = x
            self.y1 = y
            self.x2 = self.x1 + width
            self.y2 = self.y1 + height
        else:
            # 输入裁剪区域时, 按裁剪区域计算实际占据区域(与原区域求交)
            self.x1 = max(x, clip.x1)
            self.y1 = max(y, clip.y1)
            self.x2 = min(x + width, clip.x2)
            self.y2 = min(y + height, clip.y2)
            assert self.x1 <= self.x2 and self.y1 <= self.y2, \
                f"矩形 ({x}, {y}, {width}, {height}) 与裁剪区域无交集"
        self.fill_color = fill_color    # 填充色: g 的灰度值 / rg 的 (r,g,b), None 表示默认(黑)

    def __contains__(self, item: tuple[int,int] | Rect):
        if isinstance(item, tuple):
            x, y = item
            return (self.x1 <= x <= self.x2) and (self.y1 <= y <= self.y2)
        elif isinstance(item, Rect):
            return ((self.x1 - TOLERANCE <= item.x1) and (item.x2 <= self.x2 + TOLERANCE) 
                    and (self.y1 - TOLERANCE <= item.y1) and (item.y2 <= self.y2 + TOLERANCE))

    def __eq__(self, value):
        if not isinstance(value, Rect):
            return False
        else:
            return ((abs(value.x1 - self.x1) <= TOLERANCE) 
                    and (abs(value.x2 - self.x2) <= TOLERANCE) 
                    and (abs(value.y1 - self.y1) <= TOLERANCE) 
                    and (abs(value.y2 - self.y2) <= TOLERANCE))

    def __str__(self):
        return self.__repr__()

    def __repr__(self):
        return f'Rect(x1={self.x1}, x2={self.x2}, y1={self.y1}, y2={self.y2}, fill_color={self.fill_color})'


class _Scope:
    """解析过程中的作用域帧

    kind:
        'q'        -- q...Q 图形状态作用域, 保存/恢复裁剪区域与线宽等状态
        'BDC'      -- /P <<...>> BDC...EMC 标记内容块, block 保存解析结果
        'Artifact' -- BMC...EMC 构件(如 /Artifact), block(Artifact 对象)保存其中的文本

    q/Q 帧放入图形状态栈, BDC/BMC 帧放入标记内容栈, 两类栈相互独立,
    以支持 q...BDC...Q...EMC 这样的交错结构。
    """
    __slots__ = ('kind', 'clip', 'line_width', 'cap_style', 'join_style',
                 'fill_color', 'stroke_color', 'font', 'block')

    def __init__(self, kind: str, clip=None, line_width=None, cap_style=None,
                 join_style=None, fill_color=None, stroke_color=None,
                 font=None, block=None):
        self.kind = kind
        self.clip = clip
        self.line_width = line_width
        self.cap_style = cap_style
        self.join_style = join_style
        self.fill_color = fill_color
        self.stroke_color = stroke_color
        self.font = font
        self.block = block


class TextItem:
    """一个 Tm + TJ/Tj 对应的文本片段"""
    def __init__(self, font: bytes | None, x: float, y: float, text: bytes,
                 parts: list[bytes], source: bytes, 
                 clip: Rect):
        """
        :param font: 字体名
        :param x:    基线坐标x
        :param y:    基线坐标y
        :param text: 已经拼合的文字内容
        :param: parts: 尚未拼合的文字内容
        :param source: 来源信息, 值为b'()'或 b'<>'
        """
        self.font = font      # 当前字体名, 如 b'F1', 未设置 Tf 时为 None
        self.x = x            # Tm 基线坐标
        self.y = y
        self.text = text      # 文字内容
        self.parts = parts    # 每个TJ/Tj指令的值, 或者说尚未进行拼合的具体内容
        self.source = source  # 来源信息, 为 b'()' 或 b'<>'

        self.clip = clip      # 裁剪矩形

        self.decoded_text = None  # 用于存储解码后的文本内容

    def __str__(self):
        return self.__repr__()

    def __repr__(self):
        return f'TextItem(font={self.font}, base_line=({self.x},{self.y}), text={self.text}, source={self.source}, clip={self.clip}, decoded_text={self.decoded_text})'

class MarkedContentBlock:
    """代表一个 /P <<...>> BDC...EMC 或 /Span <<...>> BDC...EMC 标记内容块"""
    def __init__(self, mark_type: bytes , mcid: int = None):
        self.mark_type = mark_type          # 标记内容块的类型, 当前为 b'P' 或者 b'Span'
        self.mcid = mcid                    # /MCID 值, 未给出时为 None
        self.text_items: list[TextItem] = []

    def __str__(self):
        return self.__repr__()

    def __repr__(self):
        return f'MarkedContentBlock(mark_type={self.mark_type}, mcid={self.mcid}, text_items={self.text_items})'

class Artifact:
    """代表一个 /Artifact BMC...EMC 构件块, 仅存储其中的文本内容,
    块内的图形指令与普通图形一样存入 ContentParser 的 rects 与 lines"""
    def __init__(self):
        self.text_items: list[TextItem] = []

    def __str__(self):
        return self.__repr__()

    def __repr__(self):
        return f'Artifact(text_items={self.text_items})'

@dataclass
class ContentStream:
    rects: list[Rect]
    lines: list[Line]
    marked_blocks: list[MarkedContentBlock]
    artifacts: list[Artifact]
    unmarked_items: list[TextItem]

# =======================  pdf 对象类  =======================

class PDFObj:
    def __init__(self, data: bytes, id: int = None, offset: int = 0):
        """
        :param offset: obj 在 data 中的起始偏移量
        """
        self.data = data
        self.parser = DictParser(data)
        self.parser.pos = offset

        self.id = id if id is not None else self._get_id()
        self.dict = self._get_dict()
        self.raw_stream = self._get_raw_stream()

        if self.raw_stream is not None:
            self.parser.skip_whitespace()
            keyword = self.parser.read_name()
            assert keyword == b'endobj'

        end = self.parser.pos
        self.data = self.data[offset:end]

    def _get_id(self) -> int:
        self.parser.skip_whitespace()
        id = self.parser.read_number()

        self.parser.skip_whitespace()
        gen_number = self.parser.read_number()
        assert gen_number == 0

        self.parser.skip_whitespace()
        keyword = self.parser.read_name()
        assert keyword == b'obj'

        return id

    def _get_dict(self) -> dict:
        self.parser.skip_whitespace()
        return self.parser.parse_dict()

    def _get_raw_stream(self) -> bytes | None:
        """
        根据/Length, 获取 beginstream 至 endstream 内的压缩或者未压缩的内容流
        """
        self.parser.skip_whitespace()
        if self.parser.pos >= len(self.data)-1:
            # 没有内容流的情形
            return 
        keyword = self.parser.read_name()

        if keyword == b'endobj':
            return
        elif keyword == b'stream':
            self.parser.skip_eol()

            start = self.parser.pos
            length = self.dict[b'Length']

            self.parser.pos = start + length
            self.parser.skip_whitespace()
            keyword_end = self.parser.read_name()
            assert keyword_end == b'endstream'

            return self.data[start:start+length]
        else:
            raise ValueError(f"Unexpect keyword {keyword} in obj{self.id}")
        
    @cached_property
    def stream(self):
        """
        当内容流为压缩内容流时(即/Filter/FlateDecode)时返回解压缩的内容流\n
        当内容流为非压缩内容流时直接返回其本身\n
        其它情形(无内容流)时返回 None
        """
        if self.raw_stream is None:
            return None
        if not b'Filter' in self.dict.keys():
            return self.raw_stream
        assert self.dict[b'Filter'] == b'FlateDecode'
        if self.raw_stream is not None:
            return zlib.decompress(self.raw_stream)

class ContentObj(PDFObj):
    def __init__(self, data, id = None, offset: int = 0):
        super().__init__(data, id, offset)

    @cached_property
    def content_parser(self):
        return ContentParser(self.stream)

    @cached_property
    def content_stream(self):
        return self.content_parser.parse()

    @property
    def rects(self):
        return self.content_stream.rects

    @property
    def lines(self):
        return self.content_stream.lines

    @property
    def marked_blocks(self):
        return self.content_stream.marked_blocks

    @property
    def artifacts(self):
        return self.content_stream.artifacts

    @property
    def unmarked_items(self):
        return self.content_stream.unmarked_items

class ObjStm(PDFObj):
    def __init__(self, data, id = None, offset: int = 0):
        super().__init__(data, id, offset)
        assert self.raw_stream is not None
        assert self.dict[b'Type'] == b'ObjStm'

    @cached_property
    def objstm_parser(self):
        return ObjStmParser(self.stream)

    def get_obj(self, id: int) -> PDFObj | None:
        return self.objstm_parser.parse_obj(id)

class CMapObj(PDFObj):
    def __init__(self, data, id = None, offset: int = 0):
        super().__init__(data, id, offset)
        assert self.raw_stream is not None

    @cached_property
    def cmap_parser(self):
        return CMapParser(self.stream)

    @cached_property
    def cmap(self):
        return self.cmap_parser.get_cmap()

    def decode(self, text: bytes) -> str:
        return ''.join(
            self.cmap[int(text[i:i+4], 16)]
            for i in range(0, len(text), 4)
        )

class XRefObj(PDFObj):
    def __init__(self, data, id = None, offset: int = 0):
        super().__init__(data, id, offset)
        assert self.raw_stream is not None
        assert self.dict[b'Type'] == b'XRef'

        self.w = self.dict[b'W']
        assert len(self.w) == 3 and all(isinstance(v,int) for v in self.w)

    @cached_property
    def xref(self) -> dict[int,tuple[int, int, int]]:
        """
        根据 id 解析偏移量, 返回xref交叉引用表id->offset, offset为元组, 第一位为生成号, 第二位按照不同情况为
        1. 类型为 1 (普通对象), 第二位为(start,gen_number), 表示起始索引和生成号
        2. 类型为 2 (压缩对象), 第二位为(所在ObjStm对象编号, 索引)
        """
        decompressed_stream = self.stream
        width = sum(self.w)  # 存储映射 obj_id -> start_offset
        result = {} 
        for i in range(0, len(decompressed_stream), width):
            obj_type = int.from_bytes(decompressed_stream[i : i + self.w[0]])
            if obj_type == 0:
                continue
            elif obj_type in (1, 2):
                num2 = int.from_bytes(decompressed_stream[i + self.w[0] : i + self.w[0] + self.w[1]])
                num3 = int.from_bytes(decompressed_stream[i + self.w[0] + self.w[1] : i + width])
                result[i//width] = (obj_type, num2, num3)
        
        return result


# ======================= 页面类、PDF文档类、表格提取类 =======================

class Page:
    def __init__(self, page_index: int, 
                 page_obj: PDFObj, 
                 content_obj: ContentObj, 
                 decode_map: dict):
        self.page_index = page_index
        self._page_obj = page_obj
        self._content_obj = content_obj
        self._decode_map = decode_map

    def _decode(self, obj):
        """
        解码标记内容块/ Artifact 构件/无标记 TextItem 内的文本\n
        注意此方法**原地修改**并返回引用\n
        :param obj: 接收 TextItem, list[TextItem], MarkedContentBlock, list[MarkedContentBlock]
        , Artifact, list[Artifact]
        """
        if isinstance(obj, TextItem):
            obj.decoded_text = self._decode_map[obj.font](obj.text)
        elif isinstance(obj, (MarkedContentBlock, Artifact)):
            for text_item in obj.text_items:
                self._decode(text_item)
        elif isinstance(obj, list):
            for item in obj:
                self._decode(item)

        return obj
    
    @cached_property
    def drawings(self):
        """
        返回 Rect 类和 Line 类构成的列表
        """
        return self._content_obj.rects + self._content_obj.lines
    
    @cached_property
    def marked_blocks(self) -> list[MarkedContentBlock]:
        """
        标记内容块, 文字已经解码
        """
        return self._decode(self._content_obj.marked_blocks)

    @cached_property
    def unmarked_items(self) -> list[TextItem]:
        """
        不属于任何标记内容的文本, 文字已经解码
        """
        return self._decode(self._content_obj.unmarked_items)

    @cached_property
    def artifacts(self) -> list[Artifact]:
        """
        Artifact构件, 文字已经解码
        """
        return self._decode(self._content_obj.artifacts)

class PageList[T]:
    def __init__(self, length: int, page_getter: Callable[[int], T]):
        self._length = length
        self._page_list = [None] * length
        self._page_getter = page_getter

    def __len__(self):
        return self._length

    @overload
    def __getitem__(self, key: int) -> T: ...
    @overload
    def __getitem__(self, key: slice) -> list[T]: ...

    def __getitem__(self, key):
        if isinstance(key, slice):
            return [self[i] for i in range(*key.indices(self._length))]
        if not isinstance(key, int):
            raise TypeError("Page index must be an integer")
        if key < 0:
            key += self._length
        if not 0 <= key < self._length:
            raise IndexError("Index out of range")
        if self._page_list[key] is None:
            self._page_list[key] = self._page_getter(key)
        return self._page_list[key]

    def __iter__(self) -> Iterator[T]:
        for i in range(self._length):
            yield self[i]


class PDFDocument:
    def __init__(self, path_or_fp: str | bytes):
        """
        :param path_or_fp: pdf 文件路径或二进制 pdf 字节流
        """
        if isinstance(path_or_fp, str):
            with open(path_or_fp,'rb') as f:
                self.data = f.read()
        elif isinstance(path_or_fp, bytes):
            self.data = path_or_fp
        else:
            raise TypeError("path_or_fp  must be str (file path) or bytes (pdf byte data)")

        self._parser = DictParser(self.data)

        self._xref = self._get_xref()
        self._trailer_dict: dict
        self._xref_obj: XRefObj | None

        self._obj_map: dict[int, PDFObj | CMapObj | ObjStm | ContentObj] = {}

        self._catalog_obj: PDFObj = self._get_obj(self._trailer_dict[b'Root'], 'PDFObj')
        self._page_root_obj: PDFObj = self._get_obj(self._catalog_obj.dict[b'Pages'],'PDFObj')

        self.page_count = len(self._page_root_obj.dict[b'Kids'])
        self.page_list: PageList[Page] = PageList(self.page_count, self._get_page)

    def _get_xref(self) -> dict[int, tuple[int, int, int]]:
        """
        解析完整的交叉引用链: 从最后一个 startxref 开始, 沿 /Prev 逐层向前,
        合并每一层的传统 xref 表(可含多个子节)与 /XRefStm 交叉引用流, 最新优先。

        过程中设置:
          self._trailer_dict: 最新一层 trailer(含 /Root /Info)
          self._xref_obj:     最新一层出现的 /XRefStm 流, 若无则为 None
        """
        self._xref_obj = None
        self._trailer_dict = None

        # 定位最后一个 startxref
        pos = self.data.rfind(b'startxref')
        assert pos != -1
        self._parser.pos = pos
        self._parser.read_name()
        self._parser.skip_whitespace()
        pos = self._parser.read_number()

        merged: dict[int, tuple[int, int, int]] = {}

        while True:
            # ---- 解析位于 pos 处的传统 xref 表 ----
            self._parser.pos = pos
            self._parser.skip_whitespace()
            keyword = self._parser.read_name()
            if keyword != b'xref':
                raise ValueError('expected b\'xref\' at offset %d, got %r' % (pos, keyword))

            classic: dict[int, tuple[int, int, int]] = {}
            # 循环读取 xref 后的若干子节, 直到遇到 trailer
            while True:
                self._parser.skip_whitespace()
                saved = self._parser.pos
                token = self._parser.read_name()
                if token == b'trailer':
                    break
                # 不是 trailer, 回退, 按子节头解析: 起始对象号 + 条目数
                self._parser.pos = saved
                start_obj_id = self._parser.read_number()
                self._parser.skip_whitespace()
                entry_count = self._parser.read_number()
                self._parser.skip_whitespace()

                for i in range(entry_count):
                    self._parser.skip_whitespace()
                    offset = self._parser.read_number()
                    self._parser.skip_whitespace()
                    gen_number = self._parser.read_number()
                    self._parser.skip_whitespace()
                    entry_type = self._parser.read_name()
                    if entry_type == b'n':
                        classic[start_obj_id + i] = (1, offset, gen_number)
                    elif entry_type == b'f':
                        # f: 空闲条目, 与压缩流中的 type 0 一样直接忽略
                        pass
                    else:
                        raise ValueError(f'unsupported xref entry type: {entry_type!r}')

            # 此时游标在 'trailer' 后
            self._parser.skip_whitespace()
            trailer_dict = self._parser.parse_dict()

            # ---- 本层条目 = 传统表 与 /XRefStm 流(若有) 之并 ----
            entries: dict[int, tuple[int, int, int]] = {}
            if b'XRefStm' in trailer_dict:
                stream = XRefObj(self.data, offset=trailer_dict[b'XRefStm'])
                if self._xref_obj is None:
                    self._xref_obj = stream
                entries.update(stream.xref)
            entries.update(classic)   # 根据 pdf 规范, 传统表和 /XRefStm 流两者互补; 在重叠的情况下, 以传统表为准

            # ---- 并入总表: 最新优先(已存在则不覆盖) ----
            for obj_id, entry in entries.items():
                if obj_id not in merged:
                    merged[obj_id] = entry

            # ---- 仅记录最新一层 trailer ----
            if self._trailer_dict is None:
                self._trailer_dict = trailer_dict

            # ---- 沿 /Prev 继续, 否则结束 ----
            if b'Prev' not in trailer_dict:
                break
            pos = trailer_dict[b'Prev']

        return merged

    def _get_obj(self, id_or_ref: int | tuple[int, int, str], type: str) -> PDFObj | CMapObj | ObjStm | ContentObj:
        if isinstance(id_or_ref, int):
            obj_id = id_or_ref
        elif isinstance(id_or_ref, tuple):
            obj_id = id_or_ref[0]

        if obj_id in self._obj_map.keys():
            return self._obj_map[obj_id]

        if self._xref[obj_id][0] == 1:
            start = self._xref[obj_id][1]

            if type == 'PDFObj':
                obj = PDFObj(self.data, offset=start)
            elif type == 'CMapObj':
                obj = CMapObj(self.data, offset=start)
            elif type == 'ObjStm':
                obj = ObjStm(self.data, offset=start)
            elif type == 'ContentObj':
                obj = ContentObj(self.data, offset=start)
            else:
                raise ValueError(f'Unsupported obj type {type}')
            
            if obj.id != obj_id:
                raise ValueError(f"Object ID mismatch: expected {obj_id}, got {obj.id}")
            
            self._obj_map[obj_id] = obj

        elif self._xref[obj_id][0] == 2:
            parent_id = self._xref[obj_id][1]
            parent_obj: ObjStm = self._get_obj(parent_id, 'ObjStm')
            obj = parent_obj.get_obj(obj_id)
            self._obj_map[obj_id] = obj

        return obj

    def _get_page(self, index: int) -> Page:
        
        page_ref = self._page_root_obj.dict[b'Kids'][index]
        page_obj: PDFObj = self._get_obj(page_ref,'PDFObj')

        content_ref = page_obj.dict[b'Contents']
        content_obj: ContentObj = self._get_obj(content_ref, 'ContentObj')

        font_refs: dict[bytes,tuple[int,int,str]] = page_obj.dict[b'Resources'][b'Font']

        decode_map: dict = {}  # font_name -> decode_callback, font_name为 bytes
        for font_name, font_ref in font_refs.items():
            font_obj: PDFObj = self._get_obj(font_ref, 'PDFObj')
            encoding = font_obj.dict[b'Encoding']
            assert encoding in (b'WinAnsiEncoding', b'Identity-H')
            assert b'Differences' not in font_obj.dict.keys()

            if encoding == b"WinAnsiEncoding":
                decode_callback = lambda text: text.decode('cp1252')

            elif encoding == b"Identity-H":
                cmap_ref: tuple[int,int,str] = font_obj.dict[b'ToUnicode']
                cmap_obj: CMapObj | None = self._get_obj(cmap_ref,'CMapObj')
                decode_callback = cmap_obj.decode

            decode_map[font_name] = decode_callback

        return Page(index, page_obj, content_obj, decode_map)

    @cached_property
    def doc_info(self) -> dict:
        self._doc_info_obj: PDFObj = self._get_obj(self._trailer_dict[b'Info'], 'PDFObj')
        _raw_doc_info = self._doc_info_obj.dict
        _doc_info = {}

        for key, value in _raw_doc_info.items():
            if value[:2] == b'\xfe\xff':
                _doc_info[key.decode()] = value.decode('utf-16')
            else:
                _doc_info[key.decode()] = value.decode()
        return _doc_info

class PDFTableExtractor:
    def __init__(self,path_or_fp: bytes | str):
        self._pdf = PDFDocument(path_or_fp)
        
    
    def get_cells(*args, **kwargs) -> dict:
        """
        根据识别策略要求, 识别对应的表格结构
        """
        ...

    def locate_text():
        """
        表格结构重建后, 将对应的文本定位到单元格中
        """
        ...

    def extract_table(self, *args):
        """
        提取指定页面中的表格，每个表格为一个 dict, 格式: 
        ```
        {
            'total_rows': 总(逻辑)行数,
            'total_cols': 总(逻辑)列数,
            'cells': [{
                'row_start': 行起始,
                'col_start': 列起始,
                'row_span': 行合并数,
                'col_span': 列合并数,
                'bbox': [x1, y1, x2, y2],
                'text': 文本内容
            }]
        }
        ```
        """
        ...

    def merge_table(self, start: int, end: int):
        """
        :param start_index: 起始页面
        :param end_index: 结束页面
        根据指定的起始和结束页面(切片语义为 [start:end] )尝试合并跨页截断的表格
        """