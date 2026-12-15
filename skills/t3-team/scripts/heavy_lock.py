#!/usr/bin/env python3
"""heavy_lock.py —— 重型命令的排队锁。

这是什么
    几个子任务同时跑全量测试、类型检查、构建，内存不够会被系统杀掉。
    重型命令经本脚本跑：同一时刻只放行一条，别的自动排队。
    锁是共享盘上的一个目录，所以共用内存的几台虚拟机之间也排得上。

用法
    python3 heavy_lock.py [--lock-dir <目录>] [--name heavy] [--label <文字>]
                          [--wait-min 120] [--stale-min 5] [--min-free-mb 0]
                          -- <命令> [参数…]
    python3 heavy_lock.py [--lock-dir <目录>] [--name heavy] --status

    --lock-dir     缺省取环境变量 T3_TEAM_LOCK_DIR；都没有就用 ~/.t3-team/locks（这把锁只管得到本机）。
    --name         锁的名字，只许小写字母、数字、下划线、横线（最长 64 个字符）。不许大写：有的盘不分大小写。
    --label        缺省取命令的第一个词。
    --wait-min     排队（含持锁等内存）最长多少分钟，从脚本进程启动起算，接受小数；到了就不跑命令，退出码 75。
    --stale-min    别人的锁，我盯着同一个 owner 文件名满这么多分钟没换，才当它的主人死了、可以清掉。
                   接受小数，不许小于 1（只有环境变量 HEAVY_LOCK_TESTING=1 时才许更小，只给测试用）。
                   几个排队的人取值不一样时，最小的那个先够条件。
    --min-free-mb  拿到锁后，/proc/meminfo 的 MemAvailable 低于它就继续持锁等着；0 不查。
                   只在 Linux 上起作用：读不到可用内存的平台（比如 macOS）提示一句，照常跑。
    --status       只读（一个字节都不写）：谁占着、当前代数、锁目录最近一次变化约多少秒前、几个人在排队；
                   写标准输出。看清了退出码 0；看不到（没权限、路径不是目录）或读不稳退出码 70，不说没人占。
    三个数字参数都要是有限的数（nan、inf 不收）。--status 后面不跟命令。

退出码
    命令自己的退出码（被信号 N 杀掉记作 128+N）。命令自己也可能退出 70、75、126、127，光看数字分不清；
    是脚本给的时候，标准错误里有一行 [heavy_lock] 开头的说明。
    75   排队或等内存超过 --wait-min，或还没起命令锁就被别人清走了：命令没有跑。
    127  命令不存在；126 命令存在但不能执行。锁照常放掉，命令没有跑。
    70   锁目录不可用、锁目录里有不认识的东西要人工处理、连续 10 轮出错、认领或起命令前的续期 5 次都没成：
         命令没有跑。
         启动命令时出了意外、不知道命令起没起来：等名下的子进程都结束才放锁，然后也是 70（命令可能跑过）。
         --status 看不到或读不稳：也是 70。
    2    命令行写错（含 --name 不合规、数字不是有限的数、--stale-min 小于 1 又不是测试模式）。
    收到 SIGINT / SIGTERM / SIGHUP 且命令还没起：128+信号号。命令已经起了：转给命令，退出码看命令。
    几样同时撞上时的先后：信号，期限（75），其余（丢锁 75、出错 70）。
    脚本自己要以 70 退出时，都先看有没有收到信号：收到了就按信号退出（128+信号号）。

锁目录放哪
    放在所有要互斥的机器都看得到的盘上（例如两台虚拟机共享挂载的任务目录下），
    并让它们用同一个 --lock-dir（或同一个 T3_TEAM_LOCK_DIR）。放在各机本地盘上只管得到本机。
    要求这块盘上目录和文件的 rename、unlink、rmdir 是原子的、由盘串行执行（协议的前提 P1；本脚本不检查）。
    只用目录和文件操作，不用 flock。锁目录只放本脚本的东西，不放别的。
    owner 文件里存着 label 和命令的前 200 个字符，--status 也会显示：命令行参数里不要放密码。

协议（十来行）  L = <lock-dir>/<name>.lock，id = 每次建候场目录都换的 32 位随机十六进制
    1. 候场：在 <lock-dir> 建自己的候场目录 W = <name>.wait-<入队时刻>-<host>-<pid>-<id>，
       里面只有一个 owner 文件 owner-<id>.<代数>.json（代数从 0 起）。
    2. 进门：只有 os.rename(W, L) 一条路，L 不存在或是空目录才成功；L 非空就是有人占着，排队。
    3. 认领：进门后马上给 owner 文件改名，代数加一，续上了锁才算到手；起命令前再续期一次。
    4. 续期：持锁期间每 20 秒给 owner 文件改名一次，代数加一。不碰文件的修改时间。
    5. 回收：每个排队的人每一轮都看 L，记下同一个 owner 文件名盯了多久（只用本机的单调钟，
       自己被挂起的时间每轮最多算 5 秒）；只有队首、并且盯满 --stale-min 它都没换，才按这个旧名字去 unlink。
       主人续期了名字就换了，旧名字删不到；认领和回收抢同一个名字，只有一个成功。文件的修改时间不参与判断。
    6. 先来后到：按（入队时刻，host，pid）排位，只有队首动手；盘上的钟只用于排位和清垃圾，不影响互斥。
    7. 清垃圾：死掉的排队者的候场目录先改名成隔离目录、再删。
    8. 起命令：启动有三种结果——起来了（等它结束）；确定没起（127 / 126）；不知道起没起（把名下的子进程
       都等完，退出码 70）。过了“启动决定”之后，不管怎么退出，都先把名下的子进程等完再放锁。
    9. 放锁：叫停续期线程，把自己带 id 的 owner 文件名删掉，再 rmdir L。

边界（不保证的事）
    N1 续期断了：从持锁脚本最近一次续期在盘上生效起（认领算第一次续期），满 --stale-min 还没有再次续上，
       锁就可能被别人拿走；之后再也续不上的也算。起因可以是脚本被挂起、机器休眠后只有它没醒、盘写不进去、
       改名一直报错。这时它的命令如果还在跑，或者它随后才起命令，就是两条并跑。
       这里的 --stale-min 是动手回收的那个人的；几个排队的人不一样时，最小的那个先够条件。
    N2 只杀脚本：只杀掉持锁脚本、没杀它的命令（比如只对脚本 kill -9），命令成了孤儿继续跑，
       --stale-min 之后锁被别人拿走，结果同 N1（实测：命令还在跑，排队的人一分多钟后拿到锁，两条命令并跑）。
    N3 不经脚本直接跑的命令，锁管不到。
    N4 “命令”指脚本直接起的那一个进程；它退出后还留在后台的后代进程不算在内。
    N5 次序尽力而为：不保证有界等待。一轮耗时超过 15 秒（盘很慢）、别的机器看到改动有延迟、机器之间钟差得多，
       次序都会乱；盘上的钟乱了也只影响次序和垃圾清得慢，反复往回拨时死掉的排队者可能一直挡在前面，
       直到后面的人期限到。这些都不影响互斥。
    N6 id 不重复靠随机数（uuid4，122 个随机位），是概率上的保证。
    N7 只支持同一版本的脚本和专用的锁目录。
    N8 期限（--wait-min）不是硬截止：只在每一轮开头、建候场目录之前、认领和起命令前续期的重试之间、
       持锁等内存时查；一轮中途过了期限，这一轮仍可能进门、起命令。
    N9 测试模式（HEAVY_LOCK_TESTING=1）可以把 --stale-min 设得比续期间隔还短，只给测试用，用自己的锁目录。
    N10 信号转发：命令在跑时收到的 SIGINT / SIGTERM / SIGHUP 由主线程转给命令，按记下的顺序每个转一次，
        大约晚 0.2 秒以内（等命令的一圈是 0.2 秒，另加调度的延迟）；命令结束之后不再转。同一种信号挨得很近，系统本来就可能并成一次；转不出去（比如命令
        换了用户）只说一句、不重试。启动结果不知道的那段时间里收到的信号只记下，转不了（没有进程对象）。
        启动脚本的人自己屏蔽了这三个信号的话，脚本收不到，命令也照样继承那个屏蔽。
    N11 脚本自己的话可能丢：标准错误写得慢（管道满了没人读）时，排着的话超过 200 句就丢；退出时最多等 1 秒。
    用法上的三条：
    * 要取消，给脚本发 SIGTERM（或杀整个进程组），不要只对脚本 kill -9：那样命令会继续跑（N2）。
      杀整个进程组时命令会收到两次（系统发一次，脚本转一次）。
    * 经它跑的命令放后台跑、轮询输出，别让调用它的工具超时把脚本杀掉（脚本被强杀，锁要等 --stale-min 才被清）。
      后台跑时把脚本的标准错误接到文件上；接到没人读的管道上，脚本的话会丢（N11），别的不受影响。
    * 脚本自己不起别的子进程；放锁前会把名下所有子进程等完（N12）。用 exec 把脚本接在一个还带着后台子进程的
      shell 后面时，那些子进程也算在名下，锁会一直占到它们结束。脚本是容器里的 1 号进程、或者被设成了
      收养孤儿进程的进程（subreaper）时，命令留在后台的后代会过继到它名下，也要等它们结束。
    * 脚本启动时把 SIGCHLD 设回默认处理（启动它的程序可能把它设成了忽略，这会一路继承下来）：这样命令的
      退出码才取得到，命令结束后进程号也不会在脚本收走它之前被别人用掉。命令因此继承默认的 SIGCHLD 处理。

只用标准库，Python 3.9+，Linux / macOS。脚本自己的话带 [heavy_lock] 前缀，由一个单独的线程写标准错误
（主线程和续期线程从不直接写，写不出去就丢）；标准输出只留给被包住的命令（--status 例外）。
命令不经 shell，也不另起会话或进程组。
"""

import argparse
import collections
import errno
import json
import math
import os
import random
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone

START_MONO = time.monotonic()  # 进程启动：期限（--wait-min）从这里起算
QUEUED_NS = time.time_ns()     # 进程启动时取一次，一生不变，重建候场目录时沿用

PREFIX = "[heavy_lock]"
RENEW_SEC = 20
POLL_BASE_SEC = 2
POLL_JITTER_SEC = 1
MEM_POLL_SEC = 10
REPORT_EVERY_SEC = 120
ALIVE_MIN_AGE = -5
ALIVE_MAX_AGE = 15
GARBAGE_SEC = 600
CREDIT_CAP_SEC = 5
MAX_BAD_ROUNDS = 10
CLAIM_TRIES = 5
FORWARD_POLL_SEC = 0.2     # 等命令时每隔这么久看一次有没有要转的信号
PRINT_QUEUE_MAX = 200      # 排着没写出去的话最多这么多句，再多就丢
PRINT_DRAIN_SEC = 1.0      # 退出前最多等这么久把话写完
STATUS_SKEW_SEC = 2.0      # --status：锁目录的修改时间比本机的钟晚这么多以内，不算“钟对不上”
EXIT_TIMEOUT = 75
EXIT_NOT_FOUND = 127
EXIT_NOT_EXEC = 126
EXIT_LOCKDIR = 70
EXIT_USAGE = 2
GUARDED_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

HOST = socket.gethostname()
HOST_SAFE = re.sub(r"[^A-Za-z0-9._-]", "_", HOST)[:64]
PID = os.getpid()
OWNER_RE = re.compile(r"^owner-([0-9a-f]{32})\.(\d+)\.json$")
NAME_RE = re.compile(r"[a-z0-9_-]{1,64}")     # 用 fullmatch：末尾带换行的不收
TESTING = os.environ.get("HEAVY_LOCK_TESTING") == "1"

RENEWED = "renewed"
NOT_RENEWED = "not_renewed"
LOST = "lost"


def start_thread_masked(thread):
    """起线程：调用的线程先屏蔽三个信号，新线程继承屏蔽，起来后马上恢复原来的屏蔽集。
    这样三个信号只会落到主线程；命令是恢复之后才起的，不会继承这个屏蔽。"""
    try:
        old = signal.pthread_sigmask(signal.SIG_BLOCK, set(GUARDED_SIGNALS))
    except (AttributeError, ValueError, OSError):
        old = None
    try:
        thread.start()
    finally:
        if old is not None:
            signal.pthread_sigmask(signal.SIG_SETMASK, old)


# ---------------------------------------------------------------- 打印（第 9 节）

class Printer(object):
    """脚本自己的话：有界队列，加一个单独的线程往标准错误（描述符 2）写。

    主线程和续期线程只往队列里放，从不直接写标准错误：标准错误是一个写满、没人读的管道时，
    卡住的只有这个线程。队列满了就丢。写出错（管道关了之类）以后的话全丢。"""

    def __init__(self):
        self.cond = threading.Condition()
        self.buf = collections.deque()
        self.busy = False       # 写线程手里正拿着一句在写
        self.dead = False       # 写不出去了，以后都丢
        self.dropped = 0
        self.thread = None
        self.encoding = "utf-8"

    def start(self):
        """起写线程（只起一次）。标准错误一开始就是关着的：不起，话全丢。"""
        with self.cond:
            if self.thread is not None or self.dead:
                return
            try:
                if sys.__stderr__ is None:     # 描述符 2 在进程启动时就不可用
                    raise OSError(errno.EBADF, "stderr closed")
                os.fstat(2)
                self.encoding = getattr(sys.__stderr__, "encoding", None) or "utf-8"
                t = threading.Thread(target=self.run, name="heavy_lock-print")
                t.daemon = True
                start_thread_masked(t)
                self.thread = t
            except Exception:
                self.dead = True

    def put(self, text):
        try:
            if self.thread is None:
                self.start()
            with self.cond:
                if self.dead:
                    return
                if len(self.buf) >= PRINT_QUEUE_MAX:
                    self.dropped += 1
                    return
                self.buf.append(text)
                self.cond.notify_all()
        except Exception:
            pass

    def run(self):
        while True:
            with self.cond:
                self.busy = False
                self.cond.notify_all()
                while not self.buf and not self.dropped:
                    self.cond.wait()
                if self.buf:
                    text = self.buf.popleft()
                else:
                    text = "标准错误写得太慢，中间有 %d 句话没写出去" % self.dropped
                    self.dropped = 0
                self.busy = True
            if not self.write(text):       # 写的时候不拿着锁
                with self.cond:
                    self.dead = True
                    self.buf.clear()
                    self.dropped = 0
                    self.busy = False
                    self.cond.notify_all()
                return

    def write(self, text):
        try:
            data = ("%s %s\n" % (PREFIX, text)).encode(self.encoding, "backslashreplace")
            while data:
                try:
                    n = os.write(2, data)
                except BlockingIOError:
                    time.sleep(0.05)       # 标准错误是非阻塞的而且满了：等的只有这个线程
                    continue
                data = data[n:]
            return True
        except Exception:
            return False

    def drain(self, timeout):
        """最多等 timeout 秒，等排着的话写完。返回写完了没有。"""
        end = time.monotonic() + timeout
        try:
            with self.cond:
                while (self.buf or self.busy or self.dropped) and not self.dead:
                    left = end - time.monotonic()
                    if left <= 0:
                        return False
                    self.cond.wait(left)
            return True
        except Exception:
            return False


PRINTER = Printer()


def say(msg):
    """脚本自己的话。只放进队列，不等、不出错；写不出去就丢，不影响协议的任何一步。"""
    PRINTER.put(msg)


def utc_iso(ns):
    return datetime.fromtimestamp(ns / 1e9, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def test_pause(point):
    spec = os.environ.get("HEAVY_LOCK_TEST_PAUSE", "") if TESTING else ""
    if spec.split(":")[0] == point and ":" in spec:
        time.sleep(float(spec.split(":")[1]))


class Exit(Exception):
    """要退出了：rc 是退出码。调用处已经把该说的话交给 say 了。"""

    def __init__(self, rc):
        Exception.__init__(self, rc)
        self.rc = rc


class UsageError(Exception):
    """命令行写错。"""


# ---------------------------------------------------------------- 信号

class Sig(object):
    """处理函数只做一件事：记下收到了哪个信号。不转发、不拿锁、不等待、不打印。
    转发由主线程在等命令的循环里做（forward），按记下的顺序每个转一次。"""

    def __init__(self):
        self.log = []      # 收到的信号，按处理函数被调用的顺序
        self.fwd = 0       # log 里已经转过的个数；只有主线程动它

    def handler(self, signum, frame):
        self.log.append(signum)

    def received(self):
        return self.log[0] if self.log else 0

    def forward(self, child):
        """把还没转的信号转给命令。只许主线程调用，只在命令还没结束时调用。
        用进程对象自己的 send_signal（它先看进程结束没有，结束了就不发）。发不出去：说一句，不重试。"""
        while self.fwd < len(self.log):
            signum = self.log[self.fwd]
            self.fwd += 1
            try:
                child.send_signal(signum)
            except Exception as e:
                say("信号 %s 没能转给命令：%s" % (signum, e))


SIG = Sig()


def sleep_checking(seconds):
    """睡 seconds 秒，收到信号就提前醒。返回是否收到过信号。"""
    end = time.monotonic() + seconds
    while time.monotonic() < end and not SIG.log:
        time.sleep(min(0.25, max(0.0, end - time.monotonic())))
    return bool(SIG.log)


# ---------------------------------------------------------------- 续期（第 4 节）

class Renewal(object):
    """owner 文件名里的代数。lo = 最后一次确认续上的代数，hi = 盘上可能已经到了的最大代数。

    续期、放锁、退出清理都在这里；lo、hi 和“丢锁”“启动中”的记号由同一把线程锁保护，
    同一时刻只有一个线程在续期。"""

    def __init__(self, lock_path, oid):
        self.lock_path = lock_path
        self.mutex = threading.Lock()
        self.last_error = None
        self.reset(oid)

    def reset(self, oid):
        with self.mutex:
            self.id = oid
            self.lo = self.hi = 0
            self.lost = False        # 丢锁的记号
            self.starting = False    # 启动决定已经通过（命令在起或在跑）
            self.announced = False   # 命令在跑时丢锁那一句已经说过

    def path(self, k):
        return os.path.join(self.lock_path, "owner-%s.%d.json" % (self.id, k))

    def renew(self):
        """返回 RENEWED / NOT_RENEWED / LOST。"""
        with self.mutex:
            new = self.hi + 1
            for k in range(self.hi, self.lo - 1, -1):
                try:
                    os.rename(self.path(k), self.path(new))
                except FileNotFoundError:
                    continue
                except OSError as e:
                    self.hi = new       # 不知道这一下在盘上生效没有：两个名字都留着
                    self.last_error = e
                    return NOT_RENEWED
                self.lo = self.hi = new
                return RENEWED
            self.lost = True
            return LOST

    def is_lost(self):
        with self.mutex:
            return self.lost

    def take_lost_announcement(self):
        """命令已经过了启动决定、锁又丢了：这一句只说一次。返回 True 表示该由调用的人说。"""
        with self.mutex:
            if self.lost and self.starting and not self.announced:
                self.announced = True
                return True
            return False

    def release(self, quiet):
        """从 hi 到 lo 逐个删带自己 id 的名字；删到了就 rmdir(L)。返回 True 删到了。
        quiet：退出清理（不说话）。调用前要先叫停续期线程并等它退出。
        “已经被别人清走”只在 lo 到 hi 全部不存在时才说。"""
        with self.mutex:
            tried = gone = 0
            for k in range(self.hi, self.lo - 1, -1):
                tried += 1
                try:
                    os.unlink(self.path(k))
                except FileNotFoundError:
                    gone += 1
                    continue
                except OSError as e:
                    if not quiet:
                        say("放锁时删 %s 失败：%s" % (self.path(k), e))
                    continue
                try:
                    os.rmdir(self.lock_path)
                except OSError:
                    pass
                return True
            if gone == tried and not quiet:
                say("放锁时发现锁已经被别人清走")
            return False


class RenewThread(threading.Thread):
    """持锁期间每 20 秒续期一次。信号屏蔽由主线程在起线程前后设置，线程里不用再屏蔽。"""

    def __init__(self, renewal):
        threading.Thread.__init__(self)
        self.daemon = True
        self.renewal = renewal
        self.stop_event = threading.Event()

    def announce(self):
        if self.renewal.take_lost_announcement():
            say("锁被别人清走了（续期断过？），命令还在跑")

    def run(self):
        warned = False
        while not self.stop_event.wait(RENEW_SEC):
            try:
                r = self.renewal.renew()
                if r == LOST:
                    self.announce()      # 命令还没过启动决定时不说：主线程会说另一句
                    return
                if r == NOT_RENEWED:
                    if not warned:
                        say("续期没成功（%s），20 秒后再试" % self.renewal.last_error)
                        warned = True
                else:
                    warned = False
            except Exception:
                pass                     # 任何意外都不能让续期线程退出

    def stop(self):
        self.stop_event.set()
        if self.is_alive():
            self.join()


# ---------------------------------------------------------------- 观察记录（第 3 节、第 5 节第 2 步 c）

class Observation(object):
    """盯着 L 里同一个 owner 文件名盯了多久。时间只用本机单调钟，由调用的人把“看到的时刻”传进来。"""

    def __init__(self):
        self.clear()

    def clear(self):
        self.name = None
        self.credited = 0.0
        self.last = None

    def observe(self, name, seen_at):
        """name：快照里 owner 文件的完整名字，或 None（快照里没有 owner 文件）。
        seen_at：列完 L、lstat 完之后读的 time.monotonic()。只有有效快照才调用。"""
        if name is None:
            self.clear()
        elif name == self.name:
            self.credited += min(max(0.0, seen_at - self.last), CREDIT_CAP_SEC)
            self.last = seen_at
        else:
            self.name = name
            self.credited = 0.0
            self.last = seen_at

    def can_reclaim(self, stale_sec):
        return self.name is not None and self.credited >= stale_sec


# ---------------------------------------------------------------- 读 L 的快照（第 5 节第 2 步 b）

class Snap(object):
    def __init__(self, kind, seen_at=None, owner=None, unknown=None, reason=""):
        self.kind = kind          # absent / empty / entries / void / notdir
        self.seen_at = seen_at
        self.owner = owner        # owner 文件完整名字（每个 id 只留代数最大的）或 None
        self.unknown = unknown or []   # [(名字, lstat 结果)]，不认识的条目
        self.reason = reason


def take_snapshot(lock_path):
    """只有 listdir(L) 自己报 NotADirectoryError 才是 notdir（调用的人立即退出）。
    lstat 报 FileNotFoundError：作废。其他 OSError（含 lstat 的 NotADirectoryError）往外抛：看的阶段出错。"""
    try:
        names = os.listdir(lock_path)
    except FileNotFoundError:
        return Snap("absent", seen_at=time.monotonic())
    except NotADirectoryError:
        return Snap("notdir")
    entries = []
    for n in names:
        try:
            st = os.lstat(os.path.join(lock_path, n))
        except FileNotFoundError:
            return Snap("void", reason="%s 里的 %s 在 lstat 时不见了" % (lock_path, n))
        entries.append((n, st))
    seen = time.monotonic()    # 列完、lstat 完之后才读
    if not entries:
        return Snap("empty", seen_at=seen)
    best = {}                  # id -> (代数, 名字)
    unknown = []
    for n, st in entries:
        m = OWNER_RE.match(n)
        if m and stat.S_ISREG(st.st_mode):
            gen = int(m.group(2))
            if m.group(1) not in best or gen > best[m.group(1)][0]:
                best[m.group(1)] = (gen, n)
        else:
            unknown.append((n, st))
    if len(best) > 1:
        return Snap("void", reason="%s 里同时有 %d 个 id 的 owner 文件" % (lock_path, len(best)))
    owner = list(best.values())[0][1] if best else None
    return Snap("entries", seen_at=seen, owner=owner, unknown=unknown)


def read_owner_file(path):
    """owner 文件的内容；读不到、不是 JSON、不是对象：空字典（显示成问号）。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def mem_available_mb():
    """Linux 的 MemAvailable（MB）。读不到（别的平台、没有这一项）：None。"""
    try:
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) / 1024.0
    except (OSError, ValueError, IndexError):
        return None
    return None


# ---------------------------------------------------------------- 排队、持锁、放锁

class Locker(object):
    AGAIN, TAIL, CLAIMED, REBUILD = "again", "tail", "claimed", "rebuild"

    def __init__(self, lock_dir, name, label, command, wait_min, stale_sec, min_free_mb):
        self.lock_dir = lock_dir
        self.name = name
        self.label = label
        self.command = command
        self.start = START_MONO                          # 期限从进程启动起算
        self.deadline = self.start + wait_min * 60.0
        self.wait_min = wait_min
        self.stale_sec = stale_sec
        self.min_free_mb = min_free_mb
        self.lock_path = os.path.join(lock_dir, name + ".lock")
        self.wait_prefix = name + ".wait-"
        self.trash_prefix = name + ".trash-"
        self.wait_re = re.compile(r"^%s\.wait-(\d{16,20})-(.+)-(\d+)-([0-9a-f]{32})$" % re.escape(name))
        self.my_key = (QUEUED_NS, HOST_SAFE, PID)
        self.obs = Observation()
        self.renewal = Renewal(self.lock_path, uuid.uuid4().hex)
        self.id = self.renewal.id
        self.bad_run = 0           # 连续出错的轮数
        self.rmdir_err = None      # “删空的 L”出的不正常的错
        self.trash_seq = 0
        self.next_report = 0.0
        self.last_now = None
        self.last_now_mono = None
        self.thread = None
        self.child = None
        self.ran = False           # 过了启动决定（之后按正常放锁办）

    # -------------------------------------------------- 小工具

    @property
    def wait_path(self):
        return os.path.join(self.lock_dir, "%s%d-%s-%d-%s" % (self.wait_prefix, QUEUED_NS, HOST_SAFE, PID, self.id))

    def new_id(self):
        self.id = uuid.uuid4().hex
        self.renewal.reset(self.id)

    def check_deadline(self):
        if time.monotonic() >= self.deadline:
            say("从启动算起超过 %s 分钟还没轮到，命令没有跑" % self.wait_min)
            raise Exit(EXIT_TIMEOUT)

    def check_signal(self):
        """收到过信号就按信号退出。每一处要以 70 退出的地方，说话之前都先调它（第 3 节的先后：信号在最前）。"""
        if SIG.log:
            raise Exit(128 + SIG.received())

    def error_rc(self):
        """过了启动决定之后要以 70 收场时用：收到过信号就给 128+信号号，否则 70。"""
        return 128 + SIG.received() if SIG.log else EXIT_LOCKDIR

    # -------------------------------------------------- 候场目录

    def build_wait(self):
        """建 W 并写 owner-<id>.0.json。每次建或重建之前先查信号和期限；每次都换新 id。"""
        while True:
            self.check_signal()
            self.check_deadline()
            self.new_id()
            try:
                os.mkdir(self.wait_path)
                data = {"host": HOST, "pid": PID, "label": self.label, "command": self.command[:200],
                        "queued_at": utc_iso(QUEUED_NS), "id": self.id}
                with open(os.path.join(self.wait_path, "owner-%s.0.json" % self.id), "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False)
                return
            except FileNotFoundError:
                try:
                    os.stat(self.lock_dir)
                except FileNotFoundError:
                    self.check_signal()
                    say("锁目录 %s 不见了" % self.lock_dir)
                    raise Exit(EXIT_LOCKDIR)
                except OSError:
                    pass
                sleep_checking(0.5)    # 目录还在：回到上面先查信号和期限，再换新 id 重建
            except OSError as e:
                self.check_signal()
                say("建不了候场目录 %s：%s" % (self.wait_path, e))
                raise Exit(EXIT_LOCKDIR)

    def rebuild_wait(self, msg):
        say(msg)
        self.build_wait()

    # -------------------------------------------------- 排队的每一轮（第 5 节）

    def acquire(self):
        self.build_wait()
        while True:
            self.check_signal()
            self.check_deadline()
            r = self.one_round()
            if r == self.CLAIMED:
                return
            if r == self.AGAIN:
                continue
            if sleep_checking(POLL_BASE_SEC + random.uniform(0, POLL_JITTER_SEC)):
                self.check_signal()

    def bad_round(self, reason):
        """出错的一轮（第 9 节）。连续 10 轮：退出码 70。"""
        self.bad_run += 1
        if self.bad_run >= MAX_BAD_ROUNDS:
            self.check_signal()
            say("连续 %d 轮出错：%s" % (MAX_BAD_ROUNDS, reason))
            raise Exit(EXIT_LOCKDIR)

    def look(self):
        """第 1、2 步：碰自己的候场目录，看别人的候场目录和 L 的快照，更新观察记录。只读不改（除了碰自己的 W）。
        返回 AGAIN（W 被清了，已重建）；或 ("void", 原因)；或 ("ok", now, 名字表, 前面的人数, 快照)。
        看的阶段的 OSError 往外抛。"""
        try:
            os.utime(self.wait_path)
            now = os.stat(self.wait_path).st_mtime
        except FileNotFoundError:
            self.rebuild_wait("我的候场目录被清掉了，已重建")
            return self.AGAIN
        self.last_now, self.last_now_mono = now, time.monotonic()

        names = os.listdir(self.lock_dir)
        mine = os.path.basename(self.wait_path)
        ahead = 0
        for n in names:
            if not n.startswith(self.wait_prefix) or n == mine:
                continue
            m = self.wait_re.match(n)
            if not m:
                continue    # 不参加排位
            try:
                st = os.lstat(os.path.join(self.lock_dir, n))
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(st.st_mode):
                continue    # 排位只数目录
            if ALIVE_MIN_AGE <= now - st.st_mtime <= ALIVE_MAX_AGE and (int(m.group(1)), m.group(2), int(m.group(3))) < self.my_key:
                ahead += 1

        snap = take_snapshot(self.lock_path)
        if snap.kind == "notdir":      # 只有 listdir(L) 的 NotADirectoryError 立即退出
            self.check_signal()
            say("锁目录 %s 不是目录，请人工处理" % self.lock_path)
            raise Exit(EXIT_LOCKDIR)
        if snap.kind == "void":
            return ("void", snap.reason)
        self.obs.observe(snap.owner if snap.kind == "entries" else None, snap.seen_at)
        return ("ok", now, names, ahead, snap)

    def one_round(self):
        """返回 CLAIMED / AGAIN（不睡直接下一轮）/ None（睡到下一轮）。

        出错的轮数怎么数（第 9 节）：看的阶段出错、快照作废、动手的阶段出错、“删空的 L”出了不正常的错，
        都算出错的一轮；重建候场目录的那一轮不算出错、也不清零；别的轮清零。"""
        # ---- 看的阶段（第 1、2 步）：出错就这一轮不动手，观察记录保持上一轮的样子
        try:
            res = self.look()
        except OSError as e:
            self.bad_round("看锁目录时出错：%s" % e)
            return None
        if res == self.AGAIN:
            return self.AGAIN          # 重建了 W：不算出错，也不清零
        if res[0] == "void":
            self.bad_round(res[1])
            return None
        _, now, names, ahead, snap = res

        # ---- 动手的阶段（第 3、4 步）：只有队首做，只按这份快照办
        err = None
        r = None
        self.rmdir_err = None
        if ahead == 0:
            try:
                if self.hands_on(snap):
                    r = self.enter()
            except OSError as e:     # 剩下的动作不做；已经做成的不回滚（观察记录在 hands_on 里已经清了）
                err = e
        if r == self.CLAIMED:
            return r
        rebuild = r[1] if isinstance(r, tuple) and r[0] == self.REBUILD else None
        if err is None and self.rmdir_err is not None:
            err = self.rmdir_err     # 删空的 L 出了不正常的错：后面不管是没进成、W 没了还是认领丢锁，都算出错的一轮
        if err is not None:
            self.bad_round("动手时出错：%s" % err)    # 先记出错（满 10 轮就退出）
            if rebuild:
                self.rebuild_wait(rebuild)            # 再重建 W
            return None                               # 然后睡到下一轮
        if rebuild:
            self.rebuild_wait(rebuild)
            return self.AGAIN          # 重建了 W：不算出错，也不清零
        self.bad_run = 0
        self.report_waiting(snap, ahead)
        self.sweep_garbage(now, names)
        return None

    def drop_empty_lock(self):
        """删空的 L：成功、已经没了、非空（有人进去了或还有别的东西）都正常；别的错记下来。"""
        try:
            os.rmdir(self.lock_path)
        except FileNotFoundError:
            pass
        except OSError as e:
            if e.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                self.rmdir_err = e

    def hands_on(self, snap):
        """第 3 步。返回 True：去第 4 步改名进门；False：到轮尾。"""
        if snap.kind == "absent":
            return True
        if snap.kind == "empty":
            self.drop_empty_lock()
            return True
        if snap.owner is not None:
            if not self.obs.can_reclaim(self.stale_sec):    # 刚好这一轮计满的，这一轮就动手
                return False
            fname = self.obs.name                            # 观察记录里那个完整的名字（带代数）
            minutes = self.obs.credited / 60.0
            info = read_owner_file(os.path.join(self.lock_path, fname))
            test_pause("before_reclaim_unlink")
            try:
                os.unlink(os.path.join(self.lock_path, fname))
            except FileNotFoundError:
                return False          # 对方续期了、放锁了，或别人先清了
            finally:
                self.obs.clear()      # 这一下 unlink 不管结果如何都清空观察记录（报别的错时不知道删没删成）
            say("清掉了 %s 上「%s」(pid %s) 留下的锁：盯了 %.1f 分钟没见它续期" % (
                info.get("host", "?"), info.get("label", "?"), info.get("pid", "?"), minutes))
            self.drop_empty_lock()
            return True               # 删成了才去进门
        # 只有不认识的条目
        if all(n.startswith(".") and stat.S_ISREG(st.st_mode) for n, st in snap.unknown):
            for n, _ in snap.unknown:
                try:
                    os.unlink(os.path.join(self.lock_path, n))
                except FileNotFoundError:
                    pass
            say("清掉锁目录里不认识的文件：%s" % "，".join(n for n, _ in snap.unknown))
            self.drop_empty_lock()
            return True
        self.check_signal()
        say("锁目录 %s 里有不认识的东西：%s，请人工处理" % (self.lock_path, "，".join(n for n, _ in snap.unknown)))
        raise Exit(EXIT_LOCKDIR)

    def enter(self):
        """第 4 步：改名进门，然后认领。返回 CLAIMED / TAIL / (REBUILD, 要说的话)。
        要重建 W 时不在这里建：由 one_round 先记账再建。"""
        try:
            os.rename(self.wait_path, self.lock_path)
        except FileNotFoundError:
            try:
                os.stat(self.lock_dir)
            except FileNotFoundError:
                self.check_signal()
                say("锁目录 %s 不见了" % self.lock_dir)
                raise Exit(EXIT_LOCKDIR)
            except OSError:
                pass
            return (self.REBUILD, "我的候场目录被清掉了，已重建")
        except OSError as e:
            if e.errno in (errno.ENOTEMPTY, errno.EEXIST):
                return self.TAIL
            self.check_signal()
            say("改名 %s -> %s 失败：%s" % (self.wait_path, self.lock_path, e))
            raise Exit(EXIT_LOCKDIR)
        test_pause("after_promote")
        if self.claim():
            return self.CLAIMED
        return (self.REBUILD, "进门后认领失败（锁在这期间被清走了），重新排队")

    def forced_renew(self, what):
        """认领、起命令前那一次：必须续上才往下走。续上返回 True；丢锁返回 False。
        没续上：先查信号，再查期限；还有次数就睡 1 秒（收到信号就醒）、再查一遍、再试。
        5 次都没续上：退出码 70。"""
        for i in range(CLAIM_TRIES):
            r = self.renewal.renew()
            if r == RENEWED:
                return True
            if r == LOST:
                return False
            self.check_signal()
            self.check_deadline()
            if i < CLAIM_TRIES - 1:
                sleep_checking(1)
                self.check_signal()
                self.check_deadline()
        self.check_signal()
        say("%s续期一直没成功（%s）" % (what, self.renewal.last_error))
        raise Exit(EXIT_LOCKDIR)

    def claim(self):
        """认领 = 进门之后的第一次续期（照 lo、hi 走，不强求 0→1）。续上返回 True；丢锁返回 False。"""
        return self.forced_renew("认领时")

    def report_waiting(self, snap, ahead):
        if time.monotonic() < self.next_report:
            return
        self.next_report = time.monotonic() + REPORT_EVERY_SEC
        waited = int((time.monotonic() - self.start) / 60.0)
        if snap.kind == "entries" and snap.owner:
            d = read_owner_file(os.path.join(self.lock_path, snap.owner))
            say("排队中：%s 上的「%s」占着，我已等 %d 分钟，前面还有 %d 个人" % (
                d.get("host", "?"), d.get("label", "?"), waited, ahead))
        else:
            say("排队中：锁刚换手，我已等 %d 分钟，前面还有 %d 个人" % (waited, ahead))

    # -------------------------------------------------- 清垃圾（第 7 节）

    def sweep_garbage(self, now, names):
        mine = os.path.basename(self.wait_path)
        for n in names:
            try:
                is_wait = n.startswith(self.wait_prefix) and n != mine
                if not (is_wait or n.startswith(self.trash_prefix)):
                    continue
                p = os.path.join(self.lock_dir, n)
                st = os.lstat(p)
                if not stat.S_ISDIR(st.st_mode) or now - st.st_mtime <= GARBAGE_SEC:
                    continue
                if n.startswith(self.trash_prefix):
                    shutil.rmtree(p, ignore_errors=True)         # 隔离目录
                    continue
                self.trash_seq += 1
                trash = os.path.join(self.lock_dir, "%s%s-%d" % (self.trash_prefix, self.id, self.trash_seq))
                os.rename(p, trash)
                shutil.rmtree(trash, ignore_errors=True)         # 只删改名成功的隔离目录
            except OSError:
                pass

    def sweep_after_claim(self):
        """认领后那一次清垃圾：重新列一遍 <lock-dir>；“现在”是估出来的——
        最后一轮读到的盘上的现在，加上本机单调钟从那以后走过的时间（协议第 7 节）。"""
        try:
            names = os.listdir(self.lock_dir)
            now = self.last_now + (time.monotonic() - self.last_now_mono)
            self.sweep_garbage(now, names)
        except (OSError, TypeError):
            pass

    # -------------------------------------------------- 持锁（第 6 节）

    def check_holding(self):
        """等内存时每次检查看三样，先后是：信号、期限、丢锁。"""
        self.check_signal()
        if time.monotonic() >= self.deadline:
            say("内存一直不够，等到期限（%s 分钟）了，放锁退出" % self.wait_min)
            raise Exit(EXIT_TIMEOUT)
        if self.renewal.is_lost():
            say("还没起命令，锁就被别人清走了，这次不跑")
            raise Exit(EXIT_TIMEOUT)

    def wait_memory(self):
        if self.min_free_mb <= 0:
            return
        first = True
        while True:
            self.check_holding()
            avail = mem_available_mb()
            if avail is None:
                say("这个平台读不到可用内存（要 Linux 的 /proc/meminfo 里的 MemAvailable），--min-free-mb 不起作用，照常跑")
                return
            if avail >= self.min_free_mb:
                return
            if first:
                say("持锁等内存：MemAvailable %.0f MB < %s MB" % (avail, self.min_free_mb))
                first = False
            end = time.monotonic() + MEM_POLL_SEC
            while time.monotonic() < end:
                self.check_holding()
                time.sleep(0.25)

    def renew_before_command(self):
        """起命令前的最后一次续期，主线程做；必须续上。"""
        if not self.forced_renew("起命令前"):
            self.check_signal()
            self.check_deadline()
            say("还没起命令，锁就被别人清走了，这次不跑")
            raise Exit(EXIT_TIMEOUT)

    def start_decision(self):
        """启动决定（第 6 节）：拿着续期那把线程锁看两样——有没有收到信号、丢锁的记号。
        有一样是真的：返回退出码（信号 128+信号号，丢锁 75），不起命令。
        都没有：记下“启动中”，返回 None；调用的人随后放开锁调用 Popen。这一下检查就是分界。"""
        with self.renewal.mutex:
            lost = self.renewal.lost
            sig = SIG.received()
            if not lost and not sig:
                self.renewal.starting = True
                return None
        if sig:
            return 128 + sig
        say("还没起命令，锁就被别人清走了，这次不跑")
        return EXIT_TIMEOUT

    def start_renew_thread(self):
        """起续期线程：主线程先屏蔽三个信号，线程继承屏蔽，线程起来后主线程马上恢复原来的屏蔽集。"""
        self.thread = RenewThread(self.renewal)
        start_thread_masked(self.thread)

    def wait_child(self):
        """等命令结束。信号由主线程在这个循环里转：每 0.2 秒看一次，按记下的顺序每个转一次。
        命令结束（wait 返回）之后不再转。"""
        while True:
            SIG.forward(self.child)
            try:
                return self.child.wait(timeout=FORWARD_POLL_SEC)
            except subprocess.TimeoutExpired:
                pass

    def reap_children(self):
        """把自己名下的子进程等完：有进程对象就等它；再 os.waitpid(-1, 0) 一直等到没有子进程为止。
        脚本自己任何地方都不起别的子进程，所以 waitpid(-1) 等到的只会是那条命令（或启动时就带着的子进程）。
        返回 waitpid(-1) 收走的个数。等的时候续期线程照常续期；没有进程对象时信号只记、转不了。"""
        while self.child is not None and self.child.returncode is None:
            try:
                self.wait_child()
            except Exception:
                time.sleep(0.1)
        n = 0
        while True:
            try:
                os.waitpid(-1, 0)
                n += 1
            except ChildProcessError:
                return n
            except OSError:
                time.sleep(0.1)      # 不该发生；宁可接着等，也不带着没等完的子进程放锁

    def run_command(self, cmd):
        self.start_renew_thread()
        self.sweep_after_claim()
        self.wait_memory()
        test_pause("before_command")
        self.renew_before_command()
        rc = self.start_decision()
        if rc is not None:
            raise Exit(rc)
        self.ran = True
        # 启动的三种结果：起来了；确定没起（Popen 抛 OSError，那个子进程 Python 已经收走）；不知道（别的任何异常）
        try:
            self.child = subprocess.Popen(cmd)
        except OSError as e:
            if self.reap_children():     # 说是没起，名下却等到了子进程：按“不知道”办
                say("命令起不来（%s），可名下等到过别的子进程结束（是这条命令，还是脚本启动时就带着的，分不清），按不知道起没起办" % e)
                return self.error_rc()
            if isinstance(e, FileNotFoundError):
                say("命令不存在：%s" % cmd[0])
                return EXIT_NOT_FOUND
            say("命令无法执行：%s（%s）" % (cmd[0], e))
            return EXIT_NOT_EXEC
        except Exception as e:
            say("启动命令时出了意外（%r），不知道命令起没起来：等名下的子进程都结束再放锁，这段时间收到的信号转不了" % (e,))
            self.reap_children()
            return self.error_rc()
        rc = self.wait_child()
        return 128 - rc if rc < 0 else rc

    # -------------------------------------------------- 收尾（第 6、9 节）

    def finish(self):
        """过了启动决定：先把名下的子进程等完。然后叫停续期线程，再清自己的东西。"""
        if self.renewal.starting:
            self.reap_children()
        if self.thread is not None:
            self.thread.stop()
        shutil.rmtree(self.wait_path, ignore_errors=True)     # 自己的候场目录
        self.renewal.release(quiet=not self.ran)

    def main_run(self, cmd):
        rc = EXIT_LOCKDIR
        try:
            self.acquire()
            rc = self.run_command(cmd)
        except Exit as e:
            rc = e.rc
        except Exception as e:       # 不该发生；不让它带着锁退出，也不让它丢下子进程（finish 里等）
            say("内部错误：%r" % (e,))
            rc = self.error_rc()
        finally:
            self.finish()
        return rc


# ---------------------------------------------------------------- --status（第 8 节）

def read_lock_state(lock_path):
    """读 L，读的时候条目不见了就重读，最多 3 次。返回 (种类, 数据)：
    absent / empty / unknown（名字表）/ owner（(代数, 内容, L 的修改时间)）/ unstable / unseen（原因）。
    只有 listdir 报 FileNotFoundError 才是 absent；别的错都是 unseen。"""
    for _ in range(3):
        try:
            names = os.listdir(lock_path)
        except FileNotFoundError:
            return "absent", None
        except OSError as e:
            return "unseen", e
        if not names:
            return "empty", None
        owners = {}
        unknown = []
        try:
            for n in names:
                st = os.lstat(os.path.join(lock_path, n))
                m = OWNER_RE.match(n)
                if m and stat.S_ISREG(st.st_mode):
                    gen = int(m.group(2))
                    if m.group(1) not in owners or gen > owners[m.group(1)][0]:
                        owners[m.group(1)] = (gen, n)
                else:
                    unknown.append(n)
            if len(owners) > 1:
                continue
            if not owners:
                return "unknown", unknown
            gen, fname = list(owners.values())[0]
            info = {}
            try:
                with open(os.path.join(lock_path, fname), "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict):     # 不是对象：当作没有内容，显示问号
                    info = data
            except FileNotFoundError:
                raise
            except (OSError, ValueError):
                pass
            return "owner", (gen, info, os.stat(lock_path).st_mtime)
        except FileNotFoundError:
            continue
        except OSError as e:
            return "unseen", e
    return "unstable", None


def do_status(lock_dir, name):
    """只读。看清了返回 0；看不到或读不稳返回 70（这时不说没人占）。"""
    lock_path = os.path.join(lock_dir, name + ".lock")
    wait_re = re.compile(r"^%s\.wait-(\d{16,20})-(.+)-(\d+)-([0-9a-f]{32})$" % re.escape(name))
    out = []
    rc = 0
    try:
        root = os.stat(lock_dir)
        if not stat.S_ISDIR(root.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "不是目录", lock_dir)
        kind, data = read_lock_state(lock_path)
    except FileNotFoundError:
        kind, data = "noroot", None
    except OSError as e:
        kind, data = "unseen", e

    if kind == "noroot":
        out.append("没人占（锁目录 %s 还不存在）" % lock_dir)
    elif kind == "unseen":
        out.append("看不到锁的状态（%s）：%s" % (lock_path, data))
        rc = EXIT_LOCKDIR
    elif kind == "unstable":
        out.append("状态读不稳，稍后再看")
        rc = EXIT_LOCKDIR
    elif kind in ("absent", "empty"):
        out.append("没人占（%s）" % lock_path)
    elif kind == "unknown":
        out.append("锁目录 %s 里只有不认识的东西：%s" % (lock_path, "，".join(data)))
    else:
        gen, info, dir_mtime = data
        who = "%s 上的「%s」pid %s" % (info.get("host", "?"), info.get("label", "?"), info.get("pid", "?"))
        if gen == 0:
            out.append("有人占：%s，认领中（代数 0）" % who)
        else:
            ago = time.time() - dir_mtime
            if -STATUS_SKEW_SEC <= ago < 0:
                ago = 0.0                  # 盘上的钟比本机快一点点：刚续完期时常见，当成“刚刚”
            if ago < 0:
                when = "两边的钟对不上"
            else:
                when = "锁目录最近一次变化约 %d 秒前" % int(ago)
                if ago > 60:
                    when += "（续期可能断了，正常每 %d 秒一次）" % RENEW_SEC
            out.append("有人占：%s，当前代数 %d，%s" % (who, gen, when))
        out.append("    命令：%s" % info.get("command", "?"))
        out.append("    锁：%s" % lock_path)

    waiting = 0
    try:
        if kind != "noroot":
            for n in os.listdir(lock_dir):
                if wait_re.match(n):
                    try:
                        st = os.lstat(os.path.join(lock_dir, n))
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode) and ALIVE_MIN_AGE <= time.time() - st.st_mtime <= ALIVE_MAX_AGE:
                        waiting += 1       # 只数目录
        out.append("近 %d 秒内碰过的候场目录约有 %d 个" % (ALIVE_MAX_AGE, waiting))
    except OSError as e:
        out.append("候场目录看不到：%s" % e)
        rc = EXIT_LOCKDIR
    try:
        sys.stdout.write("\n".join(out) + "\n")
        sys.stdout.flush()
    except Exception:
        pass
    return rc


# ---------------------------------------------------------------- main

USAGE = "heavy_lock.py [选项] -- <命令> [参数…]  |  heavy_lock.py [选项] --status"

EPILOG = """\
退出码：命令自己的退出码（被信号 N 杀掉记作 128+N）；75 等超过 --wait-min 或还没起命令锁就丢了，命令没跑；
127 / 126 命令不存在 / 不能执行；70 锁目录有问题、连续出错，或启动命令时出了意外（等名下子进程结束后）；
2 命令行写错；命令还没起就收到 SIGINT / SIGTERM / SIGHUP：128+信号号。--status：看清了 0，看不到 70。
取消：给脚本发 SIGTERM，它会转给命令并等命令结束；不要只对脚本 kill -9（命令会继续跑，锁过几分钟被别人拿走）。
--wait-min 从脚本启动起算，只在几个检查点查，不是硬截止。--min-free-mb 只在 Linux 上起作用。
要互斥的机器必须用同一个锁目录、同一个 --name、同一版本的脚本。完整说明见脚本开头。
"""


class Parser(argparse.ArgumentParser):
    def error(self, message):       # 不让 argparse 自己往标准错误写
        raise UsageError(message)


def name_type(s):
    if not NAME_RE.fullmatch(s):
        raise argparse.ArgumentTypeError("只许小写字母、数字、下划线、横线，最长 64 个字符：%r" % s)
    return s


def run(argv):
    if "--" in argv:
        i = argv.index("--")
        own, cmd = argv[:i], argv[i + 1:]
    else:
        own, cmd = argv, []
    ap = Parser(prog="heavy_lock.py", usage=USAGE, epilog=EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lock-dir", default=None, help="锁目录（缺省取 T3_TEAM_LOCK_DIR，再缺省 ~/.t3-team/locks）")
    ap.add_argument("--name", type=name_type, default="heavy", help="锁的名字，只许小写字母、数字、下划线、横线（缺省 %(default)s）")
    ap.add_argument("--label", default=None, help="显示用的说明（缺省取命令的第一个词）")
    ap.add_argument("--wait-min", type=float, default=120, help="排队最长多少分钟，从脚本启动起算（缺省 %(default)s）")
    ap.add_argument("--stale-min", type=float, default=5,
                    help="盯着同一个 owner 文件名满多少分钟没换才回收（缺省 %(default)s，不许小于 1）")
    ap.add_argument("--min-free-mb", type=float, default=0,
                    help="持锁等 MemAvailable 不低于它（缺省 %(default)s：不查）。只在 Linux 上起作用，别的平台提示一句、照常跑")
    ap.add_argument("--status", action="store_true", help="只读地看锁的状态（看清了退出码 0，看不到 70）")
    try:
        args = ap.parse_args(own)
        for flag, v in (("--wait-min", args.wait_min), ("--stale-min", args.stale_min), ("--min-free-mb", args.min_free_mb)):
            if not math.isfinite(v):
                ap.error("%s 要是有限的数：%r" % (flag, v))
        wait_sec, stale_sec = args.wait_min * 60.0, args.stale_min * 60.0
        if not (math.isfinite(wait_sec) and math.isfinite(stale_sec)):
            ap.error("--wait-min、--stale-min 太大了")
        if args.stale_min <= 0 or (args.stale_min < 1 and not TESTING):
            ap.error("--stale-min 不许小于 1（测试才可以更小：HEAVY_LOCK_TESTING=1）")
        if args.wait_min < 0:
            ap.error("--wait-min 不许是负数")
        if args.status and cmd:
            ap.error("--status 后面不跟命令")
        if not args.status and not cmd:
            ap.error("缺少命令")
    except UsageError as e:
        say("命令行写错：%s" % e)
        say("用法：%s（--help 看全部）" % USAGE)
        return EXIT_USAGE

    if not args.status:
        for s in GUARDED_SIGNALS:        # 在任何盘操作之前装好
            signal.signal(s, SIG.handler)
        try:
            # 启动脚本的程序可能把 SIGCHLD 设成了忽略（会一路继承下来）：那样子进程一退出就被系统收走，
            # 取不到命令的退出码，进程号也可能在转发信号之前被别人用掉。设回默认。
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        except (AttributeError, ValueError, OSError):
            pass
        PRINTER.start()

    lock_dir = args.lock_dir or os.environ.get("T3_TEAM_LOCK_DIR")
    if not lock_dir:
        lock_dir = os.path.expanduser("~/.t3-team/locks")
        say("没有指定 --lock-dir 也没有 T3_TEAM_LOCK_DIR，用 %s：这把锁只管得到本机" % lock_dir)
    lock_dir = os.path.abspath(lock_dir)

    if args.status:
        return do_status(lock_dir, args.name)

    try:
        os.makedirs(lock_dir, exist_ok=True)
    except OSError as e:
        if SIG.log:
            return 128 + SIG.received()
        say("锁目录不可用：%s" % e)
        return EXIT_LOCKDIR

    label = args.label if args.label else cmd[0]
    lk = Locker(lock_dir, args.name, label, " ".join(cmd), args.wait_min, stale_sec, args.min_free_mb)
    return lk.main_run(cmd)


def main(argv):
    try:
        return run(argv)
    finally:
        PRINTER.drain(PRINT_DRAIN_SEC)     # 退出前最多等 1 秒把话写完


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
