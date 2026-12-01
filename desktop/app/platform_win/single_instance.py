import hashlib
import time
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from .job_object import NamedMutex
from ..config import DESKTOP


class SingleInstance:
    def __init__(self):
        self.name = "Shiying-" + hashlib.sha256(str(DESKTOP).casefold().encode()).hexdigest()[:24]
        self.mutex = NamedMutex("Local\\" + self.name, own=True)
        self.server = None
        self.pending = False
        self.activate = None

    def start(self):
        if self.mutex.existed:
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
        if not self.mutex.existed:
            self.mutex.release(self.mutex.handle)
        self.mutex.close()
