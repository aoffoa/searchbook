#!/bin/sh
# SearchBook — เปิด LM Studio local server อัตโนมัติตอน login
# Idempotent: ถ้า server รันอยู่แล้ว lms จะ return ทันที (ไม่ทำลายของเดิม)
# ทดสอบแล้ว: ทำงานได้แม้ LM Studio app ปิดอยู่ (headless)
sleep 5
"$HOME/.lmstudio/bin/lms" server start -p 1235 >> "$HOME/.lmstudio/server-start.log" 2>&1
