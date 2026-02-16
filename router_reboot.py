#!/usr/bin/env python3

import argparse
import http.cookiejar
import sys
import urllib.error
import urllib.parse
import urllib.request


class RouterClient:
    def __init__(self, base_url: str, username: str, password: str, timeout: int, verbose: bool):
        self.base_url = base_url.rstrip("/")
        self.username = username
        self.password = password
        self.timeout = timeout
        self.verbose = verbose
        self.cookie_jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookie_jar))

    def _url(self, path: str) -> str:
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{self.base_url}{path}"

    def _request(self, method: str, path: str, data: bytes | None = None, headers: dict | None = None):
        url = self._url(path)
        req = urllib.request.Request(url=url, data=data, method=method)
        for key, value in (headers or {}).items():
            req.add_header(key, value)

        if self.verbose:
            print(f"-> {method} {url}")
            if data is not None:
                preview = data.decode("utf-8", errors="replace")
                print(f"   body: {preview}")

        try:
            with self.opener.open(req, timeout=self.timeout) as response:
                body = response.read()
                status = response.getcode()
                response_headers = dict(response.headers.items())
        except urllib.error.HTTPError as err:
            body = err.read()
            status = err.code
            response_headers = dict(err.headers.items())
        except urllib.error.URLError as err:
            raise RuntimeError(f"Network error calling {url}: {err}") from err

        if self.verbose:
            print(f"<- {status} {url}")
        return status, response_headers, body

    def _cookie_value(self, name: str):
        for cookie in self.cookie_jar:
            if cookie.name == name:
                return cookie.value
        return None

    def login(self) -> None:
        self._request("GET", "/login_inter.asp")

        login_form = urllib.parse.urlencode({"User": self.username, "Passwd": self.password}).encode("utf-8")
        status, _, _ = self._request(
            "POST",
            "/goform/webLogin",
            data=login_form,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": self.base_url,
                "Referer": f"{self.base_url}/login_inter.asp",
            },
        )

        if status not in (200, 302):
            raise RuntimeError(f"Login failed with HTTP {status}")

        login_cookie = self._cookie_value("loginName")
        if login_cookie != self.username:
            raise RuntimeError(
                "Login did not set expected login cookie "
                f"(expected loginName={self.username!r}, got {login_cookie!r})"
            )

    def reboot(self) -> str:
        self._request("GET", "/management/reboot.asp")
        status, _, body = self._request(
            "POST",
            "/goform/reboot",
            data=b"n/a",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": self.base_url,
                "Referer": f"{self.base_url}/management/reboot.asp",
            },
        )
        response_text = body.decode("utf-8", errors="replace").strip()

        if status != 200:
            raise RuntimeError(f"Reboot request failed with HTTP {status}; body={response_text!r}")

        return response_text


def normalize_base_url(router: str) -> str:
    if router.startswith("http://") or router.startswith("https://"):
        return router.rstrip("/")
    return f"http://{router.rstrip('/')}"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Log into a router and trigger reboot using the captured HAR flow.")
    parser.add_argument("--router", default="192.168.1.1", help="Router host or URL (default: 192.168.1.1)")
    parser.add_argument("--username", default="admin", help="Router username")
    parser.add_argument("--password", default="admin", help="Router password")
    parser.add_argument("--timeout", type=int, default=10, help="HTTP timeout in seconds")
    parser.add_argument("--verbose", action="store_true", help="Print request and response details")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    base_url = normalize_base_url(args.router)

    client = RouterClient(
        base_url=base_url,
        username=args.username,
        password=args.password,
        timeout=args.timeout,
        verbose=args.verbose,
    )

    try:
        client.login()
        reboot_response = client.reboot()
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if reboot_response == "0":
        print(f"Reboot accepted by {base_url} (response: 0)")
    else:
        print(f"Reboot request sent to {base_url} (response: {reboot_response!r})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
