// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package gardener

import (
	"testing"
)

func TestPullSecretRef(t *testing.T) {
	if got := pullSecretRef(""); got != nil {
		t.Fatalf("pullSecretRef(\"\") = %+v, want nil", got)
	}
	got := pullSecretRef(ImagePullSecretName)
	if got == nil || got.Name != ImagePullSecretName {
		t.Fatalf("pullSecretRef(%q) = %+v, want Name=%q", ImagePullSecretName, got, ImagePullSecretName)
	}
}
