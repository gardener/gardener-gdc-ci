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
	"context"
	"errors"
	"strings"
	"sync"
	"testing"
	"time"

	gardencorev1 "github.com/gardener/gardener/pkg/apis/core/v1"
	gardencorev1beta1 "github.com/gardener/gardener/pkg/apis/core/v1beta1"
	operatorv1alpha1 "github.com/gardener/gardener/pkg/apis/operator/v1alpha1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

type scriptedReader struct {
	mu    sync.Mutex
	calls int
	getFn func(call int, key client.ObjectKey, obj client.Object) error
}

func (r *scriptedReader) Get(_ context.Context, key client.ObjectKey, obj client.Object, _ ...client.GetOption) error {
	r.mu.Lock()
	r.calls++
	call := r.calls
	r.mu.Unlock()
	return r.getFn(call, key, obj)
}

func (r *scriptedReader) List(_ context.Context, _ client.ObjectList, _ ...client.ListOption) error {
	return errors.New("List not implemented in scriptedReader")
}

func makeOperatorExtension(gen, obsGen int64, conds ...gardencorev1beta1.Condition) *operatorv1alpha1.Extension {
	return &operatorv1alpha1.Extension{
		ObjectMeta: metav1.ObjectMeta{
			Name:       "provider-gdch",
			Generation: gen,
		},
		Status: operatorv1alpha1.ExtensionStatus{
			ObservedGeneration: obsGen,
			Conditions:         conds,
		},
	}
}

func cond(t gardencorev1beta1.ConditionType, status gardencorev1beta1.ConditionStatus, reason, message string) gardencorev1beta1.Condition {
	return gardencorev1beta1.Condition{
		Type:    t,
		Status:  status,
		Reason:  reason,
		Message: message,
	}
}

func allHealthyConditions() []gardencorev1beta1.Condition {
	return []gardencorev1beta1.Condition{
		cond(operatorv1alpha1.ExtensionInstalled, gardencorev1beta1.ConditionTrue, "ReconcileSucceeded", "Extension installed successfully"),
		cond(operatorv1alpha1.ExtensionHealthy, gardencorev1beta1.ConditionTrue, "RuntimeHealthy", "All runtime resources are healthy"),
		cond(operatorv1alpha1.ExtensionAdmissionHealthy, gardencorev1beta1.ConditionTrue, "AdmissionHealthy", "All admission resources are healthy"),
	}
}

func TestWaitForOperatorExtensionReady(t *testing.T) {
	t.Run("succeeds once ObservedGeneration reaches Generation and all 3 conditions are True", func(t *testing.T) {
		reader := &scriptedReader{
			getFn: func(call int, key client.ObjectKey, obj client.Object) error {
				if key.Name != "provider-gdch" {
					t.Errorf("unexpected object key %v", key)
				}
				ext := obj.(*operatorv1alpha1.Extension)
				switch call {
				case 1:
					// Stale generation even though all conditions are True.
					makeOperatorExtension(3, 2, allHealthyConditions()...).DeepCopyInto(ext)
				case 2:
					// ObservedGeneration caught up, but RuntimeHealthy still Progressing.
					makeOperatorExtension(3, 3,
						cond(operatorv1alpha1.ExtensionInstalled, gardencorev1beta1.ConditionTrue, "ReconcileSucceeded", "ok"),
						cond(operatorv1alpha1.ExtensionHealthy, gardencorev1beta1.ConditionProgressing, "RolloutInProgress", "updating deployment"),
						cond(operatorv1alpha1.ExtensionAdmissionHealthy, gardencorev1beta1.ConditionTrue, "AdmissionHealthy", "ok"),
					).DeepCopyInto(ext)
				default:
					makeOperatorExtension(3, 3, allHealthyConditions()...).DeepCopyInto(ext)
				}
				return nil
			},
		}

		err := WaitForOperatorExtensionReady(context.Background(), reader, "provider-gdch", 5*time.Millisecond, 500*time.Millisecond)
		if err != nil {
			t.Fatalf("WaitForOperatorExtensionReady() returned unexpected error: %v", err)
		}
		if reader.calls < 3 {
			t.Fatalf("expected at least 3 polls before succeeding, got %d", reader.calls)
		}
	})

	t.Run("does not succeed while ObservedGeneration is behind Generation", func(t *testing.T) {
		reader := &scriptedReader{
			getFn: func(_ int, _ client.ObjectKey, obj client.Object) error {
				makeOperatorExtension(5, 4, allHealthyConditions()...).DeepCopyInto(obj.(*operatorv1alpha1.Extension))
				return nil
			},
		}

		err := WaitForOperatorExtensionReady(context.Background(), reader, "provider-gdch", 5*time.Millisecond, 40*time.Millisecond)
		if err == nil {
			t.Fatal("expected timeout error when ObservedGeneration < Generation, got nil")
		}
		for _, want := range []string{"generation=5", "observedGeneration=4"} {
			if !strings.Contains(err.Error(), want) {
				t.Errorf("error %q missing %q", err.Error(), want)
			}
		}
	})

	t.Run("does not succeed when Generation is zero", func(t *testing.T) {
		reader := &scriptedReader{
			getFn: func(_ int, _ client.ObjectKey, obj client.Object) error {
				makeOperatorExtension(0, 0, allHealthyConditions()...).DeepCopyInto(obj.(*operatorv1alpha1.Extension))
				return nil
			},
		}

		err := WaitForOperatorExtensionReady(context.Background(), reader, "provider-gdch", 5*time.Millisecond, 40*time.Millisecond)
		if err == nil {
			t.Fatal("expected timeout error when Generation == 0, got nil")
		}
	})

	t.Run("does not succeed when Installed is False and surfaces full operator error message on timeout", func(t *testing.T) {
		operatorMsg := `failed pulling OCI artifact ghcr.io/gardener/gardener-gdc-ci/gardener-extension-provider-gdch-helm:0.5.12: dial tcp 140.82.113.34:443: i/o timeout`
		reader := &scriptedReader{
			getFn: func(_ int, _ client.ObjectKey, obj client.Object) error {
				makeOperatorExtension(7, 7,
					cond(operatorv1alpha1.ExtensionInstalled, gardencorev1beta1.ConditionFalse, "ReconcileFailed", operatorMsg),
					cond(operatorv1alpha1.ExtensionHealthy, gardencorev1beta1.ConditionTrue, "RuntimeHealthy", "ok"),
					cond(operatorv1alpha1.ExtensionAdmissionHealthy, gardencorev1beta1.ConditionTrue, "AdmissionHealthy", "ok"),
				).DeepCopyInto(obj.(*operatorv1alpha1.Extension))
				return nil
			},
		}

		err := WaitForOperatorExtensionReady(context.Background(), reader, "provider-gdch", 5*time.Millisecond, 40*time.Millisecond)
		if err == nil {
			t.Fatal("expected timeout error when Installed=False, got nil")
		}
		for _, want := range []string{
			"generation=7",
			"observedGeneration=7",
			"Installed=False",
			"ReconcileFailed",
			operatorMsg,
			"RuntimeHealthy=True",
			"AdmissionHealthy=True",
		} {
			if !strings.Contains(err.Error(), want) {
				t.Errorf("error %q missing %q", err.Error(), want)
			}
		}
	})

	unhealthyCases := []struct {
		name      string
		conds     []gardencorev1beta1.Condition
		wantToken string
	}{
		{
			name: "RuntimeHealthy is False",
			conds: []gardencorev1beta1.Condition{
				cond(operatorv1alpha1.ExtensionInstalled, gardencorev1beta1.ConditionTrue, "ReconcileSucceeded", "ok"),
				cond(operatorv1alpha1.ExtensionHealthy, gardencorev1beta1.ConditionFalse, "DeploymentUnhealthy", "pod ImagePullBackOff"),
				cond(operatorv1alpha1.ExtensionAdmissionHealthy, gardencorev1beta1.ConditionTrue, "AdmissionHealthy", "ok"),
			},
			wantToken: "RuntimeHealthy=False(reason=DeploymentUnhealthy, message=pod ImagePullBackOff)",
		},
		{
			name: "RuntimeHealthy is missing",
			conds: []gardencorev1beta1.Condition{
				cond(operatorv1alpha1.ExtensionInstalled, gardencorev1beta1.ConditionTrue, "ReconcileSucceeded", "ok"),
				cond(operatorv1alpha1.ExtensionAdmissionHealthy, gardencorev1beta1.ConditionTrue, "AdmissionHealthy", "ok"),
			},
			wantToken: "RuntimeHealthy=<missing>",
		},
		{
			name: "AdmissionHealthy is False",
			conds: []gardencorev1beta1.Condition{
				cond(operatorv1alpha1.ExtensionInstalled, gardencorev1beta1.ConditionTrue, "ReconcileSucceeded", "ok"),
				cond(operatorv1alpha1.ExtensionHealthy, gardencorev1beta1.ConditionTrue, "RuntimeHealthy", "ok"),
				cond(operatorv1alpha1.ExtensionAdmissionHealthy, gardencorev1beta1.ConditionFalse, "AdmissionUnhealthy", "webhook not ready"),
			},
			wantToken: "AdmissionHealthy=False(reason=AdmissionUnhealthy, message=webhook not ready)",
		},
		{
			name: "AdmissionHealthy is missing",
			conds: []gardencorev1beta1.Condition{
				cond(operatorv1alpha1.ExtensionInstalled, gardencorev1beta1.ConditionTrue, "ReconcileSucceeded", "ok"),
				cond(operatorv1alpha1.ExtensionHealthy, gardencorev1beta1.ConditionTrue, "RuntimeHealthy", "ok"),
			},
			wantToken: "AdmissionHealthy=<missing>",
		},
	}

	for _, tc := range unhealthyCases {
		t.Run("does not succeed when "+tc.name, func(t *testing.T) {
			reader := &scriptedReader{
				getFn: func(_ int, _ client.ObjectKey, obj client.Object) error {
					makeOperatorExtension(2, 2, tc.conds...).DeepCopyInto(obj.(*operatorv1alpha1.Extension))
					return nil
				},
			}

			err := WaitForOperatorExtensionReady(context.Background(), reader, "provider-gdch", 5*time.Millisecond, 40*time.Millisecond)
			if err == nil {
				t.Fatalf("expected timeout error when %s, got nil", tc.name)
			}
			if !strings.Contains(err.Error(), tc.wantToken) {
				t.Errorf("error %q missing %q", err.Error(), tc.wantToken)
			}
		})
	}

	t.Run("handles transient Get error before succeeding", func(t *testing.T) {
		reader := &scriptedReader{
			getFn: func(call int, _ client.ObjectKey, obj client.Object) error {
				if call <= 2 {
					return errors.New("apiserver temporarily unavailable")
				}
				makeOperatorExtension(4, 4, allHealthyConditions()...).DeepCopyInto(obj.(*operatorv1alpha1.Extension))
				return nil
			},
		}

		err := WaitForOperatorExtensionReady(context.Background(), reader, "provider-gdch", 5*time.Millisecond, 500*time.Millisecond)
		if err != nil {
			t.Fatalf("WaitForOperatorExtensionReady() failed after transient Get error: %v", err)
		}
		if reader.calls < 3 {
			t.Fatalf("expected at least 3 calls, got %d", reader.calls)
		}
	})

	t.Run("surfaces persistent Get error on timeout", func(t *testing.T) {
		reader := &scriptedReader{
			getFn: func(_ int, _ client.ObjectKey, _ client.Object) error {
				return errors.New("connection refused")
			},
		}

		err := WaitForOperatorExtensionReady(context.Background(), reader, "provider-gdch", 5*time.Millisecond, 40*time.Millisecond)
		if err == nil {
			t.Fatal("expected timeout error, got nil")
		}
		if !strings.Contains(err.Error(), "connection refused") {
			t.Errorf("error %q missing persistent get error", err.Error())
		}
	})

	t.Run("validates required arguments", func(t *testing.T) {
		if err := WaitForOperatorExtensionReady(context.Background(), nil, "provider-gdch", time.Millisecond, time.Second); err == nil {
			t.Error("expected error for nil client")
		}
		reader := &scriptedReader{getFn: func(int, client.ObjectKey, client.Object) error { return nil }}
		if err := WaitForOperatorExtensionReady(context.Background(), reader, "", time.Millisecond, time.Second); err == nil {
			t.Error("expected error for empty extension name")
		}
	})
}

func makeControllerDeployment(name string, helm *gardencorev1.HelmControllerDeployment) *gardencorev1.ControllerDeployment {
	return &gardencorev1.ControllerDeployment{
		ObjectMeta: metav1.ObjectMeta{
			Name: name,
		},
		Helm: helm,
	}
}

func TestWaitForControllerDeploymentHelmChart(t *testing.T) {
	const (
		expectedRef = "ghcr.io/gardener/gardener-gdc-ci/gardener-extension-provider-gdch-helm:0.5.12-dev-abc1234"
		staleRef    = "ghcr.io/gardener/gardener-gdc-ci/gardener-extension-provider-gdch-helm:0.5.11-dev-bc58151"
	)

	t.Run("succeeds immediately on exact match", func(t *testing.T) {
		reader := &scriptedReader{
			getFn: func(_ int, key client.ObjectKey, obj client.Object) error {
				if key.Name != "provider-gdch" {
					t.Errorf("unexpected key %v", key)
				}
				makeControllerDeployment("provider-gdch", &gardencorev1.HelmControllerDeployment{
					OCIRepository: &gardencorev1.OCIRepository{
						Ref: ptr.To(expectedRef),
					},
				}).DeepCopyInto(obj.(*gardencorev1.ControllerDeployment))
				return nil
			},
		}

		err := WaitForControllerDeploymentHelmChart(context.Background(), reader, "provider-gdch", expectedRef, 5*time.Millisecond, 500*time.Millisecond)
		if err != nil {
			t.Fatalf("WaitForControllerDeploymentHelmChart() returned unexpected error: %v", err)
		}
		if reader.calls != 1 {
			t.Fatalf("expected 1 poll, got %d", reader.calls)
		}
	})

	t.Run("waits through stale ref and transient error until updated ref appears", func(t *testing.T) {
		reader := &scriptedReader{
			getFn: func(call int, _ client.ObjectKey, obj client.Object) error {
				cd := obj.(*gardencorev1.ControllerDeployment)
				switch call {
				case 1:
					return errors.New("transient virtual-garden api error")
				case 2:
					makeControllerDeployment("provider-gdch", &gardencorev1.HelmControllerDeployment{
						OCIRepository: &gardencorev1.OCIRepository{
							Ref: ptr.To(staleRef),
						},
					}).DeepCopyInto(cd)
				default:
					makeControllerDeployment("provider-gdch", &gardencorev1.HelmControllerDeployment{
						OCIRepository: &gardencorev1.OCIRepository{
							Ref: ptr.To(expectedRef),
						},
					}).DeepCopyInto(cd)
				}
				return nil
			},
		}

		err := WaitForControllerDeploymentHelmChart(context.Background(), reader, "provider-gdch", expectedRef, 5*time.Millisecond, 500*time.Millisecond)
		if err != nil {
			t.Fatalf("WaitForControllerDeploymentHelmChart() returned unexpected error: %v", err)
		}
		if reader.calls < 3 {
			t.Fatalf("expected at least 3 polls, got %d", reader.calls)
		}
	})

	nilCases := []struct {
		name string
		helm *gardencorev1.HelmControllerDeployment
	}{
		{name: "nil Helm", helm: nil},
		{name: "nil OCIRepository", helm: &gardencorev1.HelmControllerDeployment{}},
		{name: "nil Ref", helm: &gardencorev1.HelmControllerDeployment{OCIRepository: &gardencorev1.OCIRepository{}}},
	}

	for _, tc := range nilCases {
		t.Run("times out with <nil> diagnostics for "+tc.name, func(t *testing.T) {
			reader := &scriptedReader{
				getFn: func(_ int, _ client.ObjectKey, obj client.Object) error {
					makeControllerDeployment("provider-gdch", tc.helm).DeepCopyInto(obj.(*gardencorev1.ControllerDeployment))
					return nil
				},
			}

			err := WaitForControllerDeploymentHelmChart(context.Background(), reader, "provider-gdch", expectedRef, 5*time.Millisecond, 40*time.Millisecond)
			if err == nil {
				t.Fatalf("expected timeout error for %s, got nil", tc.name)
			}
			for _, want := range []string{expectedRef, "<nil>"} {
				if !strings.Contains(err.Error(), want) {
					t.Errorf("error %q missing %q", err.Error(), want)
				}
			}
		})
	}

	t.Run("reports last observed stale ref on timeout", func(t *testing.T) {
		reader := &scriptedReader{
			getFn: func(_ int, _ client.ObjectKey, obj client.Object) error {
				makeControllerDeployment("provider-gdch", &gardencorev1.HelmControllerDeployment{
					OCIRepository: &gardencorev1.OCIRepository{
						Ref: ptr.To(staleRef),
					},
				}).DeepCopyInto(obj.(*gardencorev1.ControllerDeployment))
				return nil
			},
		}

		err := WaitForControllerDeploymentHelmChart(context.Background(), reader, "provider-gdch", expectedRef, 5*time.Millisecond, 40*time.Millisecond)
		if err == nil {
			t.Fatal("expected timeout error on stale ref, got nil")
		}
		for _, want := range []string{expectedRef, staleRef} {
			if !strings.Contains(err.Error(), want) {
				t.Errorf("error %q missing %q", err.Error(), want)
			}
		}
	})

	t.Run("validates required arguments", func(t *testing.T) {
		reader := &scriptedReader{getFn: func(int, client.ObjectKey, client.Object) error { return nil }}
		if err := WaitForControllerDeploymentHelmChart(context.Background(), nil, "provider-gdch", expectedRef, time.Millisecond, time.Second); err == nil {
			t.Error("expected error for nil client")
		}
		if err := WaitForControllerDeploymentHelmChart(context.Background(), reader, "", expectedRef, time.Millisecond, time.Second); err == nil {
			t.Error("expected error for empty deployment name")
		}
		if err := WaitForControllerDeploymentHelmChart(context.Background(), reader, "provider-gdch", "", time.Millisecond, time.Second); err == nil {
			t.Error("expected error for empty expected chart ref")
		}
	})
}
