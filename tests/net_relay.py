"""TCP-релей між симулятором і MQTT-брокером: імітація обриву зв'язку.

    python -m tests.net_relay --cut-file cut.flag          # слухає 18831, брокер 127.0.0.1:1883
    python run_env.py tests.net_relay --cloud              # хмарний брокер із .env, до нього TLS

З --cloud релей є мережевим шлюзом симулятора: модуль Esp01 у SimulIDE не вміє TLS,
тому від Uno приймається звичайний TCP на 127.0.0.1, а в інтернет іде лише TLS із
перевіркою сертифіката брокера.

Поки файл-прапорець існує, байти в обидва боки відкидаються (як при зникненні Wi-Fi):
брокер не дізнається про обрив, доки не мине keepalive. Коли файл видаляють, старі з'єднання
закриваються, і пристрій підключається заново.

Напрямок "брокер -> пристрій" має затримку --delay (як у справжній мережі). Без неї відповідь
локального брокера приходить швидше, ніж модуль ESP-01 у SimulIDE встигає передати "SEND OK",
а модуль має один буфер без черги, тому PUBACK і команди губляться.
"""
from __future__ import annotations

import argparse
import asyncio
import datetime
import os
import ssl

connections: set[tuple] = set()


def log(text: str) -> None:
    print(f"{datetime.datetime.now():%H:%M:%S.%f}"[:-3], text, flush=True)


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--listen", type=int, default=18831)
    ap.add_argument("--upstream", default="127.0.0.1:1883")
    ap.add_argument("--cloud", action="store_true", help="брокер MQTT_HOST:MQTT_PORT зі змінних середовища, TLS")
    ap.add_argument("--cut-file", default="cut.flag")
    ap.add_argument("--delay", type=float, default=0.15, help="затримка порцій до пристрою, с")
    args = ap.parse_args()
    if args.cloud:
        args.upstream = f"{os.environ['MQTT_HOST']}:{os.environ.get('MQTT_PORT', '8883')}"
    host, port = args.upstream.rsplit(":", 1)
    tls = ssl.create_default_context() if args.cloud else None

    def is_cut() -> bool:
        return os.path.exists(args.cut_file)

    async def pipe(reader, writer, label: str, last: dict, delay: float) -> None:
        loop = asyncio.get_running_loop()
        while data := await reader.read(4096):
            # чекаємо, доки з моменту останнього обміну в будь-який бік мине delay
            while delay and (wait := last["t"] + delay - loop.time()) > 0:
                await asyncio.sleep(wait)
            if is_cut():
                log(f"ОБРИВ: відкинуто {len(data)} байт {label}")
                continue
            writer.write(data)
            await writer.drain()
            last["t"] = loop.time()

    async def on_client(dev_reader, dev_writer) -> None:
        if is_cut():                                   # під час обриву з'єднання "висить" без відповіді
            log("з'єднання під час обриву: дані не передаються")
            connections.add((dev_writer,))
            try:
                while await dev_reader.read(4096):
                    pass
            except OSError:
                pass
            return
        broker_reader, broker_writer = await asyncio.open_connection(host, int(port), ssl=tls)
        pair = (dev_writer, broker_writer)
        connections.add(pair)
        log("пристрій підключився")
        last = {"t": 0.0}
        up = asyncio.create_task(pipe(dev_reader, broker_writer, "від пристрою", last, 0))
        down = asyncio.create_task(pipe(broker_reader, dev_writer, "від брокера", last, args.delay))
        done, _ = await asyncio.wait({up, down}, return_when=asyncio.FIRST_COMPLETED)
        if is_cut():                                   # брокер не повинен дізнатися про обрив
            await asyncio.wait({down})
        for task in (up, down):
            task.cancel()
        for writer in pair:
            writer.close()
        connections.discard(pair)
        log("з'єднання закрито")

    async def watch() -> None:
        was_cut = is_cut()
        while True:
            await asyncio.sleep(0.2)
            now_cut = is_cut()
            if now_cut != was_cut:
                was_cut = now_cut
                if now_cut:
                    log("=== ЗВ'ЯЗОК ОБІРВАНО ===")
                else:
                    log("=== ЗВ'ЯЗОК ВІДНОВЛЕНО ===")
                    for group in list(connections):
                        for writer in group:
                            writer.close()
                    connections.clear()

    server = await asyncio.start_server(on_client, "127.0.0.1", args.listen)
    log(f"релей 127.0.0.1:{args.listen} -> {args.upstream}{' (TLS)' if tls else ''}")
    async with server:
        await asyncio.gather(server.serve_forever(), watch())


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
