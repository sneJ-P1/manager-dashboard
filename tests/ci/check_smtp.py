import asyncio
import os
import ssl
import subprocess
import sys
import tempfile
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "ingest"))
from report import _smtp_send


async def main() -> None:
    received: list[bytes] = []
    tls_used = asyncio.Event()
    message_received = asyncio.Event()

    with tempfile.TemporaryDirectory() as temporary_directory:
        certificate = Path(temporary_directory) / "smtp-test.pem"
        private_key = Path(temporary_directory) / "smtp-test.key"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-keyout",
                str(private_key),
                "-out",
                str(certificate),
                "-subj",
                "/CN=127.0.0.1",
                "-addext",
                "subjectAltName=IP:127.0.0.1,DNS:localhost",
                "-addext",
                "basicConstraints=critical,CA:TRUE",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_context.load_cert_chain(certificate, private_key)

        async def handle_client(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ) -> None:
            tls_active = False
            in_data = False
            data: list[bytes] = []

            async def reply(value: bytes) -> None:
                writer.write(value + b"\r\n")
                await writer.drain()

            await reply(b"220 ci-smtp ESMTP ready")
            try:
                while line := await reader.readline():
                    command = line.decode("ascii", "replace").strip()
                    upper = command.upper()
                    if in_data:
                        if line == b".\r\n":
                            received.append(b"".join(data))
                            message_received.set()
                            in_data = False
                            data.clear()
                            await reply(b"250 queued")
                        else:
                            data.append(line[1:] if line.startswith(b"..") else line)
                    elif upper.startswith("EHLO") or upper.startswith("HELO"):
                        if tls_active:
                            await reply(b"250 ci-smtp")
                        else:
                            writer.write(b"250-ci-smtp\r\n250-STARTTLS\r\n250 HELP\r\n")
                            await writer.drain()
                    elif upper == "STARTTLS":
                        await reply(b"220 begin TLS")
                        await writer.start_tls(server_context)
                        tls_active = True
                        tls_used.set()
                    elif upper.startswith("MAIL FROM:") or upper.startswith("RCPT TO:"):
                        await reply(b"250 accepted")
                    elif upper == "DATA":
                        in_data = True
                        await reply(b"354 end with dot")
                    elif upper == "QUIT":
                        await reply(b"221 bye")
                        break
                    else:
                        await reply(b"250 ok")
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except ConnectionError:
                    pass

        server = await asyncio.start_server(handle_client, host="127.0.0.1", port=0)
        port = server.sockets[0].getsockname()[1]
        message = EmailMessage()
        message["From"] = "reports@example.test"
        message["To"] = "recipient@example.test"
        message["Subject"] = "CI SMTP delivery check"
        message.set_content("This message must be accepted over STARTTLS.")

        settings = {
            "SMTP_HOST": "127.0.0.1",
            "SMTP_PORT": str(port),
            "SMTP_STARTTLS": "true",
            "SMTP_USE_SSL": "false",
            "SMTP_TIMEOUT_SECONDS": "5",
            "SMTP_USERNAME": "",
            "SMTP_PASSWORD": "",
            "SSL_CERT_FILE": str(certificate),
        }
        try:
            with patch.dict(os.environ, settings, clear=False):
                await asyncio.to_thread(_smtp_send, message)
            await asyncio.wait_for(message_received.wait(), timeout=5)
            assert tls_used.is_set(), "smtp_starttls_not_used"
            assert len(received) == 1, "smtp_message_not_accepted_once"
            assert b"CI SMTP delivery check" in received[0], "smtp_subject_missing"
            assert b"recipient@example.test" in received[0], "smtp_recipient_missing"
        finally:
            server.close()
            await server.wait_closed()

    print("SMTP message accepted by the local STARTTLS test server.")


if __name__ == "__main__":
    asyncio.run(main())
