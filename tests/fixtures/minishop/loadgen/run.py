"""Load generator: drives the shop through the gateway."""


def buy(client, cart_id):
    return client.post(f"/api/payment/pay/{cart_id}")
