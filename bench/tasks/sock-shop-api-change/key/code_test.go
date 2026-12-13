package payment

import (
	"encoding/json"
	"testing"
)

func TestCodeWhenAuthorised(t *testing.T) {
	a, err := NewAuthorisationService(100).Authorise(40)
	if err != nil || a.Code != "authorised" {
		t.Fatalf("want code authorised, got %q (err %v)", a.Code, err)
	}
}

func TestCodeWhenOverLimit(t *testing.T) {
	a, err := NewAuthorisationService(100).Authorise(140)
	if err != nil || a.Code != "declined_over_limit" {
		t.Fatalf("want code declined_over_limit, got %q (err %v)", a.Code, err)
	}
}

func TestCodeIsInTheJSON(t *testing.T) {
	a, _ := NewAuthorisationService(100).Authorise(140)
	raw, _ := json.Marshal(a)
	var got map[string]interface{}
	if err := json.Unmarshal(raw, &got); err != nil {
		t.Fatal(err)
	}
	if got["code"] != "declined_over_limit" {
		t.Fatalf("want a `code` key in the response JSON, got %s", raw)
	}
}
