import re
from pathlib import Path

from payment import app


class Client:
    def post(self, path):
        return path


def test_loadgen_call_reaches_a_route():
    from loadgen.run import buy

    prefix = re.search(r"location (\S+)/ \{", Path("gateway/nginx.conf").read_text()).group(1)  # /api/payment
    path = buy(Client(), "7")
    assert path.startswith(prefix)
    assert path[len(prefix) :].replace("/7", "/<id>") in app.ROUTES
