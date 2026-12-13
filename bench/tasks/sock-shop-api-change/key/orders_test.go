package payment

import (
	"encoding/json"
	"testing"
)

// The orders service (another repo) reads the response as {"authorised": bool, "message": string}.
func TestOrdersCanStillReadTheResponse(t *testing.T) {
	a, _ := NewAuthorisationService(100).Authorise(40)
	raw, _ := json.Marshal(a)
	var got struct {
		Authorised *bool   `json:"authorised"`
		Message    *string `json:"message"`
	}
	if err := json.Unmarshal(raw, &got); err != nil {
		t.Fatal(err)
	}
	if got.Authorised == nil || !*got.Authorised || got.Message == nil || *got.Message != "Payment authorised" {
		t.Fatalf("orders would misread %s", raw)
	}
}
