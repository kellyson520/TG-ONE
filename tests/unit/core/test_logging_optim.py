import unittest
import logging
import time
import os
import shutil
from pathlib import Path
from core.logging import BufferedRotatingFileHandler, _ConsolidatedFilter

class TestLoggingOptimization(unittest.TestCase):
    def setUp(self):
        self.test_dir = Path("tests/temp/logging_test")
        if self.test_dir.exists():
            shutil.rmtree(self.test_dir, ignore_errors=True)
        self.test_dir.mkdir(parents=True, exist_ok=True)
        self.log_file = self.test_dir / "test_buffer_fresh.log"
        self.handlers_to_close = []
        
    def tearDown(self):
        for h in self.handlers_to_close:
            try:
                h.close()
            except Exception: pass
        if self.test_dir.exists():
            try:
                shutil.rmtree(self.test_dir, ignore_errors=True)
            except Exception: pass

    def test_buffer_logic(self):
        print("\nStarting test_buffer_logic...")
        handler = BufferedRotatingFileHandler(
            filename=str(self.log_file),
            buffer_size=10,
            flush_interval=1.0
        )
        self.handlers_to_close.append(handler)
        
        # 使用随机名称避免冲突
        import uuid
        logger = logging.getLogger(f"test_buffer_{uuid.uuid4().hex[:6]}")
        logger.handlers = []
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False # 禁止传向 root

        # 1. 写入 5 条日志 (未达 buffer_size)
        print("Writing first 5 messages...")
        for i in range(5):
            logger.info(f"Buffered Message {i}")
        
        # 验证文件是否仍为空
        time.sleep(0.1)
        size = os.path.getsize(self.log_file) if self.log_file.exists() else 0
        print(f"File size after 5 messages: {size}")
        self.assertEqual(size, 0)

        # 2. 写入接下来的 5 条日志 (总计 10 条，触发 buffer_size)
        print("Writing next 5 messages (total 10)...")
        for i in range(5, 10):
            logger.info(f"Buffered Message {i}")
        
        # 给一点点磁盘 I/O 时间
        time.sleep(0.2)
        size_after = os.path.getsize(self.log_file) if self.log_file.exists() else 0
        print(f"File size after 10 messages: {size_after}")
        self.assertTrue(size_after > 0)
        
        # 3. 验证 ERROR 级立即落盘
        print("Testing immediate ERROR log...")
        error_log = self.test_dir / "error_test.log"
        err_handler = BufferedRotatingFileHandler(filename=str(error_log), buffer_size=100)
        self.handlers_to_close.append(err_handler)
        
        err_logger = logging.getLogger(f"test_error_{uuid.uuid4().hex[:6]}")
        err_logger.handlers = []
        err_logger.addHandler(err_handler)
        err_logger.propagate = False
        
        err_logger.error("Immediate Error Message")
        time.sleep(0.1)
        err_size = os.path.getsize(error_log) if error_log.exists() else 0
        print(f"Error log size: {err_size}")
        self.assertTrue(err_size > 0)

    def test_background_flusher_writes_without_new_records(self):
        """没有后续日志时也要在 flush_interval 内落盘（线上 app.log 静默的根因）"""
        log_file = self.test_dir / "test_background_flush.log"
        handler = BufferedRotatingFileHandler(
            filename=str(log_file),
            buffer_size=100,
            flush_interval=0.5,
        )
        self.handlers_to_close.append(handler)

        import uuid
        logger = logging.getLogger(f"test_bg_flush_{uuid.uuid4().hex[:6]}")
        logger.handlers = []
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False

        # 只写一条：旧实现要等下一条日志进来才会检查 flush_interval
        logger.info("single buffered message")
        deadline = time.time() + 3.0
        while time.time() < deadline:
            if log_file.exists() and log_file.stat().st_size > 0:
                break
            time.sleep(0.1)

        self.assertTrue(log_file.exists(), "日志文件未被创建")
        self.assertIn("single buffered message", log_file.read_text(encoding="utf-8"))

    def test_telethon_clock_noise_is_rate_limited(self):
        log_filter = _ConsolidatedFilter()

        very_new = logging.LogRecord(
            "telethon.network.mtprotostate",
            logging.WARNING,
            __file__,
            1,
            "Server sent a very new message with ID 123, ignoring",
            (),
            None,
        )
        repeated_very_new = logging.LogRecord(
            "telethon.network.mtprotostate",
            logging.WARNING,
            __file__,
            2,
            "Server sent a very new message with ID 456, ignoring",
            (),
            None,
        )
        ignored = logging.LogRecord(
            "telethon.network.mtprotosender",
            logging.WARNING,
            __file__,
            3,
            "Security error while unpacking a received message: Too many messages had to be ignored consecutively",
            (),
            None,
        )
        repeated_ignored = logging.LogRecord(
            "telethon.network.mtprotosender",
            logging.WARNING,
            __file__,
            4,
            "Security error while unpacking a received message: Too many messages had to be ignored consecutively",
            (),
            None,
        )

        self.assertTrue(log_filter.filter(very_new))
        self.assertFalse(log_filter.filter(repeated_very_new))
        self.assertTrue(log_filter.filter(ignored))
        self.assertFalse(log_filter.filter(repeated_ignored))

if __name__ == "__main__":
    unittest.main()
