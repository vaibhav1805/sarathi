package payment

import "testing"

func TestAuthorisedUpToTheLimit(t *testing.T) {
	a, err := NewAuthorisationService(100).Authorise(100)
	if err != nil || !a.Authorised || a.Message != "Payment authorised" {
		t.Fatalf("got %+v (err %v)", a, err)
	}
}

func TestDeclinedOverTheLimit(t *testing.T) {
	a, err := NewAuthorisationService(100).Authorise(100.5)
	if err != nil || a.Authorised || a.Message != "Payment declined: amount exceeds 100.00" {
		t.Fatalf("got %+v (err %v)", a, err)
	}
}

func TestInvalidAmounts(t *testing.T) {
	for _, amount := range []float32{0, -1} {
		if _, err := NewAuthorisationService(100).Authorise(amount); err != ErrInvalidPaymentAmount {
			t.Fatalf("amount %v: want ErrInvalidPaymentAmount, got %v", amount, err)
		}
	}
}
