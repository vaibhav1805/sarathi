// Frontend: calls payment through the gateway.
function checkout(cartId) {
  return fetch('/api/payment/pay/' + cartId, { method: 'POST' });
}
