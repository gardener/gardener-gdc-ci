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

package candidateimages

import (
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

const (
	testRegistry  = "ghcr.io/gardener/gardener-gdc-ci"
	staleRegistry = "harbor.org.internal/library/private-cloud-staging"
	testExtTag    = "v0.5.12-dev-aaa1111"
	testMCMTag    = "v0.5.12-dev-bbb2222"
	testCCMTag    = "v0.5.12-dev-ccc3333"
	staleTag      = "v0.5.11-dev-bc58151"
	testShootNS   = "shoot--garden--sh-aaa1111"
	testDigest    = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
)

func runningPod(namespace, podName, containerName, image string) corev1.Pod {
	repo, _, _ := strings.Cut(image, ":")
	return corev1.Pod{
		ObjectMeta: metav1.ObjectMeta{
			Namespace: namespace,
			Name:      podName,
		},
		Spec: corev1.PodSpec{
			Containers: []corev1.Container{
				{Name: containerName, Image: image},
			},
		},
		Status: corev1.PodStatus{
			Phase: corev1.PodRunning,
			ContainerStatuses: []corev1.ContainerStatus{
				{
					Name:    containerName,
					Ready:   true,
					Image:   image,
					ImageID: repo + "@" + testDigest,
					State: corev1.ContainerState{
						Running: &corev1.ContainerStateRunning{},
					},
				},
			},
		},
	}
}

func allMatchingPods() []corev1.Pod {
	return []corev1.Pod{
		runningPod("garden", "gardener-extension-admission-gdch-1", AdmissionContainerName, testRegistry+"/"+AdmissionImageName+":"+testExtTag),
		runningPod("garden", "gardener-operator-0", "gardener-operator", "europe-docker.pkg.dev/gardener-project/releases/gardener/operator:v1.154.1"),
		runningPod("runtime-extension-provider-gdch", "gardener-extension-provider-gdch-runtime-1", RuntimeExtensionContainerName, testRegistry+"/"+ExtensionProviderImageName+":"+testExtTag),
		runningPod("extension-provider-gdch-abc12", "gardener-extension-provider-gdch-1", SeedExtensionContainerName, testRegistry+"/"+ExtensionProviderImageName+":"+testExtTag),
		runningPod(testShootNS, "cloud-controller-manager-1", CCMContainerName, testRegistry+"/"+CCMImageName+":"+testCCMTag),
		runningPod(testShootNS, "machine-controller-manager-1", MCMContainerName, testRegistry+"/"+MCMImageName+":"+testMCMTag),
		runningPod(testShootNS, "kube-apiserver-0", "kube-apiserver", "registry.k8s.io/kube-apiserver:v1.35.0"),
	}
}

func defaultExpected(t *testing.T) []ExpectedContainer {
	t.Helper()
	expected, err := Expected(Options{
		Registry:                   testRegistry,
		ExtensionTag:               testExtTag,
		MCMTag:                     testMCMTag,
		CCMTag:                     testCCMTag,
		ShootControlPlaneNamespace: testShootNS,
	})
	if err != nil {
		t.Fatalf("Expected() failed: %v", err)
	}
	return expected
}

func TestExpected(t *testing.T) {
	t.Run("builds all 5 components with distinct tags and trims trailing registry slash", func(t *testing.T) {
		expected, err := Expected(Options{
			Registry:                   testRegistry + "/",
			ExtensionTag:               testExtTag,
			MCMTag:                     testMCMTag,
			CCMTag:                     testCCMTag,
			ShootControlPlaneNamespace: testShootNS,
		})
		if err != nil {
			t.Fatalf("Expected() failed: %v", err)
		}
		if len(expected) != 5 {
			t.Fatalf("got %d expected containers, want 5", len(expected))
		}
		want := []ExpectedContainer{
			{
				Name:               "admission-gdch",
				Namespace:          "garden",
				ContainerName:      "gardener-extension-admission-gdch",
				ExpectedRepository: testRegistry + "/gardener-extension-admission-gdch",
				ExpectedTag:        testExtTag,
			},
			{
				Name:               "provider-gdch-runtime",
				Namespace:          "runtime-extension-provider-gdch",
				ContainerName:      "gardener-extension-provider-gdch-runtime",
				ExpectedRepository: testRegistry + "/gardener-extension-provider-gdch",
				ExpectedTag:        testExtTag,
			},
			{
				Name:               "provider-gdch-seed",
				NamespacePrefix:    "extension-provider-gdch-",
				ContainerName:      "gardener-extension-provider-gdch",
				ExpectedRepository: testRegistry + "/gardener-extension-provider-gdch",
				ExpectedTag:        testExtTag,
			},
			{
				Name:               "cloud-controller-manager",
				Namespace:          testShootNS,
				ContainerName:      "gdch-cloud-controller-manager",
				ExpectedRepository: testRegistry + "/cloud-controller-manager-gdch",
				ExpectedTag:        testCCMTag,
			},
			{
				Name:               "machine-controller-manager-provider-gdch",
				Namespace:          testShootNS,
				ContainerName:      "machine-controller-manager-provider-gdch",
				ExpectedRepository: testRegistry + "/machine-controller-manager-provider-gdch",
				ExpectedTag:        testMCMTag,
			},
		}
		for i := range want {
			if expected[i] != want[i] {
				t.Errorf("expected[%d] = %+v, want %+v", i, expected[i], want[i])
			}
		}
	})

	t.Run("defaults empty MCMTag and CCMTag to ExtensionTag", func(t *testing.T) {
		expected, err := Expected(Options{
			Registry:                   testRegistry,
			ExtensionTag:               testExtTag,
			ShootControlPlaneNamespace: testShootNS,
		})
		if err != nil {
			t.Fatalf("Expected() failed: %v", err)
		}
		for _, exp := range expected {
			if exp.ExpectedTag != testExtTag {
				t.Errorf("%s ExpectedTag = %q, want %q", exp.Name, exp.ExpectedTag, testExtTag)
			}
		}
	})

	t.Run("rejects missing required inputs", func(t *testing.T) {
		invalid := []Options{
			{ExtensionTag: testExtTag, ShootControlPlaneNamespace: testShootNS},
			{Registry: testRegistry, ShootControlPlaneNamespace: testShootNS},
			{Registry: testRegistry, ExtensionTag: testExtTag},
		}
		for _, opts := range invalid {
			if _, err := Expected(opts); err == nil {
				t.Errorf("Expected(%+v) succeeded, want error", opts)
			}
		}
	})
}

func TestVerify(t *testing.T) {
	t.Run("succeeds when all 5 components match exact tag", func(t *testing.T) {
		observed, err := Verify(defaultExpected(t), allMatchingPods())
		if err != nil {
			t.Fatalf("Verify() returned unexpected error: %v", err)
		}
		if len(observed) != 5 {
			t.Fatalf("got %d observed containers, want 5", len(observed))
		}
	})

	t.Run("succeeds when containers use digest-pinned form <tag>@sha256:<64-hex>", func(t *testing.T) {
		pods := allMatchingPods()
		for i := range pods {
			if pods[i].Spec.Containers[0].Name == AdmissionContainerName || pods[i].Spec.Containers[0].Name == CCMContainerName {
				pods[i].Spec.Containers[0].Image += "@" + testDigest
			}
		}
		if _, err := Verify(defaultExpected(t), pods); err != nil {
			t.Fatalf("Verify() failed for digest-pinned images: %v", err)
		}
	})

	t.Run("rejects malformed digest suffix", func(t *testing.T) {
		pods := allMatchingPods()
		pods[0].Spec.Containers[0].Image += "@sha256:not-a-valid-digest"
		if _, err := Verify(defaultExpected(t), pods); err == nil {
			t.Fatal("expected error for malformed digest suffix, got nil")
		}
	})

	t.Run("rejects wrong repository even when tag matches", func(t *testing.T) {
		pods := allMatchingPods()
		pods[4].Spec.Containers[0].Image = staleRegistry + "/" + CCMImageName + ":" + testCCMTag
		_, err := Verify(defaultExpected(t), pods)
		if err == nil {
			t.Fatal("expected error for wrong repository with matching tag, got nil")
		}
		if !strings.Contains(err.Error(), "cloud-controller-manager") {
			t.Errorf("error %q missing cloud-controller-manager", err.Error())
		}
	})

	t.Run("succeeds with multiple healthy replicas matching expected tag", func(t *testing.T) {
		pods := append(
			allMatchingPods(),
			runningPod("extension-provider-gdch-abc12", "gardener-extension-provider-gdch-2", SeedExtensionContainerName, testRegistry+"/"+ExtensionProviderImageName+":"+testExtTag),
		)
		observed, err := Verify(defaultExpected(t), pods)
		if err != nil {
			t.Fatalf("Verify() failed with multiple healthy replicas: %v", err)
		}
		if len(observed) != 6 {
			t.Fatalf("got %d observed containers, want 6", len(observed))
		}
	})

	t.Run("rejects empty or invalid expected specifications", func(t *testing.T) {
		if _, err := Verify(nil, allMatchingPods()); err == nil {
			t.Error("expected error for empty expected slice")
		}
		if _, err := Verify([]ExpectedContainer{{Name: "broken", Namespace: "garden"}}, allMatchingPods()); err == nil {
			t.Error("expected error for missing container/repository/tag")
		}
		if _, err := Verify([]ExpectedContainer{{
			Name:               "broken",
			ContainerName:      "c",
			ExpectedRepository: "r",
			ExpectedTag:        "t",
		}}, allMatchingPods()); err == nil {
			t.Error("expected error for missing namespace and namespace prefix")
		}
	})

	staleCases := []struct {
		name          string
		podIdx        int
		componentName string
		staleImage    string
	}{
		{
			name:          "stale Harbor image on admission-gdch",
			podIdx:        0,
			componentName: "admission-gdch",
			staleImage:    staleRegistry + "/" + AdmissionImageName + ":" + staleTag,
		},
		{
			name:          "stale Harbor image on provider-gdch-runtime",
			podIdx:        2,
			componentName: "provider-gdch-runtime",
			staleImage:    staleRegistry + "/" + ExtensionProviderImageName + ":" + staleTag,
		},
		{
			name:          "stale Harbor image on provider-gdch-seed",
			podIdx:        3,
			componentName: "provider-gdch-seed",
			staleImage:    staleRegistry + "/" + ExtensionProviderImageName + ":" + staleTag,
		},
		{
			name:          "stale Harbor image on cloud-controller-manager",
			podIdx:        4,
			componentName: "cloud-controller-manager",
			staleImage:    staleRegistry + "/" + CCMImageName + ":" + staleTag,
		},
		{
			name:          "stale Harbor image on machine-controller-manager-provider-gdch",
			podIdx:        5,
			componentName: "machine-controller-manager-provider-gdch",
			staleImage:    staleRegistry + "/" + MCMImageName + ":" + staleTag,
		},
	}

	for _, tc := range staleCases {
		t.Run(tc.name, func(t *testing.T) {
			pods := allMatchingPods()
			pods[tc.podIdx].Spec.Containers[0].Image = tc.staleImage

			_, err := Verify(defaultExpected(t), pods)
			if err == nil {
				t.Fatalf("expected error for %s, got nil", tc.name)
			}
			for _, want := range []string{tc.componentName, tc.staleImage, "phase=Running"} {
				if !strings.Contains(err.Error(), want) {
					t.Errorf("error %q missing %q", err.Error(), want)
				}
			}
		})
	}

	t.Run("fails on partial rollout when active old pod coexists with new pod", func(t *testing.T) {
		pods := append(
			allMatchingPods(),
			runningPod("extension-provider-gdch-abc12", "gardener-extension-provider-gdch-old", SeedExtensionContainerName, staleRegistry+"/"+ExtensionProviderImageName+":"+staleTag),
		)

		_, err := Verify(defaultExpected(t), pods)
		if err == nil {
			t.Fatal("expected error during partial rollout with active old pod, got nil")
		}
		for _, want := range []string{"provider-gdch-seed", "gardener-extension-provider-gdch-old", staleTag} {
			if !strings.Contains(err.Error(), want) {
				t.Errorf("error %q missing %q", err.Error(), want)
			}
		}
	})

	t.Run("ignores terminating, Succeeded, and Failed old pods when healthy new pod is running", func(t *testing.T) {
		now := metav1.NewTime(time.Now())
		terminatingOld := runningPod("extension-provider-gdch-abc12", "gardener-extension-provider-gdch-terminating", SeedExtensionContainerName, staleRegistry+"/"+ExtensionProviderImageName+":"+staleTag)
		terminatingOld.DeletionTimestamp = &now

		succeededOld := runningPod(testShootNS, "cloud-controller-manager-succeeded", CCMContainerName, staleRegistry+"/"+CCMImageName+":"+staleTag)
		succeededOld.Status.Phase = corev1.PodSucceeded

		failedOld := runningPod(testShootNS, "machine-controller-manager-failed", MCMContainerName, staleRegistry+"/"+MCMImageName+":"+staleTag)
		failedOld.Status.Phase = corev1.PodFailed

		pods := append(allMatchingPods(), terminatingOld, succeededOld, failedOld)
		observed, err := Verify(defaultExpected(t), pods)
		if err != nil {
			t.Fatalf("Verify() unexpectedly failed with terminating/terminal old pods: %v", err)
		}
		if len(observed) != 5 {
			t.Fatalf("got %d observed containers, want 5", len(observed))
		}
	})

	t.Run("fails when a component is missing", func(t *testing.T) {
		pods := allMatchingPods()
		// Remove provider-gdch-seed pod (index 3).
		pods = append(pods[:3], pods[4:]...)

		_, err := Verify(defaultExpected(t), pods)
		if err == nil {
			t.Fatal("expected error when provider-gdch-seed is missing, got nil")
		}
		for _, want := range []string{"provider-gdch-seed", "no active container was found"} {
			if !strings.Contains(err.Error(), want) {
				t.Errorf("error %q missing %q", err.Error(), want)
			}
		}
	})

	t.Run("fails when container has expected image but is Pending or not yet started", func(t *testing.T) {
		pods := allMatchingPods()
		pods[4].Status.Phase = corev1.PodPending
		pods[4].Status.ContainerStatuses[0].Ready = false
		pods[4].Status.ContainerStatuses[0].ImageID = ""
		pods[4].Status.ContainerStatuses[0].State = corev1.ContainerState{
			Waiting: &corev1.ContainerStateWaiting{Reason: "ContainerCreating"},
		}

		_, err := Verify(defaultExpected(t), pods)
		if err == nil {
			t.Fatal("expected error when container is Pending, got nil")
		}
		for _, want := range []string{"cloud-controller-manager", "phase=Pending", "ContainerCreating"} {
			if !strings.Contains(err.Error(), want) {
				t.Errorf("error %q missing %q", err.Error(), want)
			}
		}
	})

	t.Run("fails when container is in CrashLoopBackOff despite Running pod phase", func(t *testing.T) {
		pods := allMatchingPods()
		pods[5].Status.Phase = corev1.PodRunning
		pods[5].Status.ContainerStatuses[0].Ready = false
		pods[5].Status.ContainerStatuses[0].State = corev1.ContainerState{
			Waiting: &corev1.ContainerStateWaiting{Reason: "CrashLoopBackOff"},
		}

		_, err := Verify(defaultExpected(t), pods)
		if err == nil {
			t.Fatal("expected error when container is in CrashLoopBackOff, got nil")
		}
		if !strings.Contains(err.Error(), "CrashLoopBackOff") {
			t.Errorf("error %q missing CrashLoopBackOff", err.Error())
		}
	})

	t.Run("fails when container has empty ImageID", func(t *testing.T) {
		pods := allMatchingPods()
		pods[0].Status.ContainerStatuses[0].ImageID = ""

		_, err := Verify(defaultExpected(t), pods)
		if err == nil {
			t.Fatal("expected error when container ImageID is empty, got nil")
		}
		if !strings.Contains(err.Error(), "admission-gdch") {
			t.Errorf("error %q missing admission-gdch", err.Error())
		}
	})

	t.Run("fails on empty pods slice", func(t *testing.T) {
		_, err := Verify(defaultExpected(t), nil)
		if err == nil {
			t.Fatal("expected error on empty pods slice, got nil")
		}
		for _, comp := range []string{
			"admission-gdch",
			"provider-gdch-runtime",
			"provider-gdch-seed",
			"cloud-controller-manager",
			"machine-controller-manager-provider-gdch",
		} {
			if !strings.Contains(err.Error(), comp) {
				t.Errorf("error %q missing component %q", err.Error(), comp)
			}
		}
	})
}
