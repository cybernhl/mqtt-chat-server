"""Server POC 入口：實作在 mqtt-chat-core python-poc/chat_proto.py 的 Server。
指定語言版為 CMP+KMP server app（composeApp），先 Android。"""
import sys
sys.path.insert(0, "../shared/python-poc")  # core submodule
from chat_proto import Server  # noqa: F401
