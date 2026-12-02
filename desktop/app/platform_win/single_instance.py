import os
import time
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from ..platform_runtime import Discovery, EngineLock, root_key


class SingleInstance:
    def __init__(self, root):
        key = root_key(root)
        self.name = "Shiying-" + key[:24]
        if os.name == "nt":
            from .job_object import NamedMutex
            self.mutex = NamedMutex("Local\\" + self.name, own=True)
            self.primary = not self.mutex.existed
            self.lock = None
        else:
            directory = Discovery(root).path.parent
            self.name = str(directory / (key[:24] + ".sock"))
            self.mutex = None
            self.lock = EngineLock(directory, key[:24] + ".window")
            self.primary = self.lock.acquire()
        self.server = None
        self.pending = False
        self.activate = None

    def start(self):
        if not self.primary:
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                socket = QLocalSocket()
                socket.connectToServer(self.name)
                if socket.waitForConnected(200):
                    socket.write(b"activate")
                    socket.waitForBytesWritten(200)
                    return False
                time.sleep(.05)
            raise RuntimeError("已有窗口正在准备，请稍后双击")
        self.server = QLocalServer()
        self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        QLocalServer.removeServer(self.name)
        if not self.server.listen(self.name):
            raise RuntimeError("无法启动窗口，请重新打开")
        self.server.newConnection.connect(self.arrived)
        return True

    def arrived(self):
        while self.server.hasPendingConnections():
            peer = self.server.nextPendingConnection()
            peer.disconnectFromServer()
            peer.deleteLater()
        if self.activate:
            self.activate()
        else:
            self.pending = True

    def close(self):
        if self.server:
            self.server.close()
        if self.mutex:
            if self.primary:
                self.mutex.release(self.mutex.handle)
            self.mutex.close()
        if self.lock:
            self.lock.close()
