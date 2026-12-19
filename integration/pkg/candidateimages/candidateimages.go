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

// Package candidateimages verifies that all candidate Gardener GDC components
// are running the expected candidate registry repositories and tags.
package candidateimages

import (
	"fmt"
	"regexp"
	"sort"
	"strings"

	corev1 "k8s.io/api/core/v1"
)

const (
	// GardenNamespace is the namespace on the runtime cluster where admission-gdch runs.
	GardenNamespace = "garden"
	// RuntimeExtensionNamespace is the namespace on the runtime cluster where provider-gdch runtime runs.
	RuntimeExtensionNamespace = "runtime-extension-provider-gdch"
	// SeedExtensionNamespacePrefix is the namespace prefix on the Seed cluster where provider-gdch runs.
	SeedExtensionNamespacePrefix = "extension-provider-gdch-"

	// AdmissionContainerName is the container name for gardener-extension-admission-gdch.
	AdmissionContainerName = "gardener-extension-admission-gdch"
	// RuntimeExtensionContainerName is the container name for provider-gdch on the runtime cluster.
	RuntimeExtensionContainerName = "gardener-extension-provider-gdch-runtime"
	// SeedExtensionContainerName is the container name for provider-gdch on the Seed cluster.
	SeedExtensionContainerName = "gardener-extension-provider-gdch"
	// CCMContainerName is the container name for the GDCH cloud-controller-manager.
	CCMContainerName = "gdch-cloud-controller-manager"
	// MCMContainerName is the container name for machine-controller-manager-provider-gdch.
	MCMContainerName = "machine-controller-manager-provider-gdch"

	// AdmissionImageName is the OCI image name for gardener-extension-admission-gdch.
	AdmissionImageName = "gardener-extension-admission-gdch"
	// ExtensionProviderImageName is the OCI image name for gardener-extension-provider-gdch.
	ExtensionProviderImageName = "gardener-extension-provider-gdch"
	// CCMImageName is the OCI image name for cloud-controller-manager-gdch.
	CCMImageName = "cloud-controller-manager-gdch"
	// MCMImageName is the OCI image name for machine-controller-manager-provider-gdch.
	MCMImageName = "machine-controller-manager-provider-gdch"
)

var digestPattern = regexp.MustCompile(`^sha256:[0-9a-f]{64}$`)

// Options configures the expected candidate component container images.
type Options struct {
	// Registry is the candidate OCI registry prefix (e.g. "ghcr.io/gardener/gardener-gdc-ci").
	Registry string
	// ExtensionTag is the candidate tag for gardener-extension-provider-gdch and admission-gdch.
	ExtensionTag string
	// MCMTag is the candidate tag for machine-controller-manager-provider-gdch. Defaults to ExtensionTag when empty.
	MCMTag string
	// CCMTag is the candidate tag for cloud-controller-manager-gdch. Defaults to ExtensionTag when empty.
	CCMTag string
	// ShootControlPlaneNamespace is the Shoot control-plane namespace on the Seed (e.g. "shoot--garden--sh-...").
	ShootControlPlaneNamespace string
}

// ExpectedContainer describes a candidate component container and its expected image repository and tag.
type ExpectedContainer struct {
	Name               string
	Namespace          string
	NamespacePrefix    string
	ContainerName      string
	ExpectedRepository string
	ExpectedTag        string
}

// ObservedContainer records a verified running candidate component container.
type ObservedContainer struct {
	ComponentName string
	Namespace     string
	PodName       string
	ContainerName string
	Image         string
	ImageID       string
	Phase         corev1.PodPhase
}

// Expected builds the list of expected candidate component containers from opts.
func Expected(opts Options) ([]ExpectedContainer, error) {
	registry := strings.TrimRight(strings.TrimSpace(opts.Registry), "/")
	if registry == "" {
		return nil, fmt.Errorf("candidate registry must not be empty")
	}
	extTag := strings.TrimSpace(opts.ExtensionTag)
	if extTag == "" {
		return nil, fmt.Errorf("extension tag must not be empty")
	}
	shootNS := strings.TrimSpace(opts.ShootControlPlaneNamespace)
	if shootNS == "" {
		return nil, fmt.Errorf("shoot control-plane namespace must not be empty")
	}
	mcmTag := strings.TrimSpace(opts.MCMTag)
	if mcmTag == "" {
		mcmTag = extTag
	}
	ccmTag := strings.TrimSpace(opts.CCMTag)
	if ccmTag == "" {
		ccmTag = extTag
	}

	return []ExpectedContainer{
		{
			Name:               "admission-gdch",
			Namespace:          GardenNamespace,
			ContainerName:      AdmissionContainerName,
			ExpectedRepository: registry + "/" + AdmissionImageName,
			ExpectedTag:        extTag,
		},
		{
			Name:               "provider-gdch-runtime",
			Namespace:          RuntimeExtensionNamespace,
			ContainerName:      RuntimeExtensionContainerName,
			ExpectedRepository: registry + "/" + ExtensionProviderImageName,
			ExpectedTag:        extTag,
		},
		{
			Name:               "provider-gdch-seed",
			NamespacePrefix:    SeedExtensionNamespacePrefix,
			ContainerName:      SeedExtensionContainerName,
			ExpectedRepository: registry + "/" + ExtensionProviderImageName,
			ExpectedTag:        extTag,
		},
		{
			Name:               "cloud-controller-manager",
			Namespace:          shootNS,
			ContainerName:      CCMContainerName,
			ExpectedRepository: registry + "/" + CCMImageName,
			ExpectedTag:        ccmTag,
		},
		{
			Name:               "machine-controller-manager-provider-gdch",
			Namespace:          shootNS,
			ContainerName:      MCMContainerName,
			ExpectedRepository: registry + "/" + MCMImageName,
			ExpectedTag:        mcmTag,
		},
	}, nil
}

// Verify checks that every expected component has at least one running/ready active container
// with the expected image repository and tag (with an optional @sha256:<64-hex> digest suffix)
// and that no active matching container runs any other repository or tag.
//
// Terminating pods (DeletionTimestamp != nil) and terminal pods (Succeeded or Failed) are ignored.
func Verify(expected []ExpectedContainer, pods []corev1.Pod) ([]ObservedContainer, error) {
	if len(expected) == 0 {
		return nil, fmt.Errorf("no expected candidate containers provided")
	}
	for _, exp := range expected {
		if exp.ContainerName == "" || exp.ExpectedRepository == "" || exp.ExpectedTag == "" {
			return nil, fmt.Errorf("invalid expected container specification for %q: container name, repository, and tag must be set", exp.Name)
		}
		if exp.Namespace == "" && exp.NamespacePrefix == "" {
			return nil, fmt.Errorf("invalid expected container specification for %q: namespace or namespace prefix must be set", exp.Name)
		}
	}

	var activePods []*corev1.Pod
	for i := range pods {
		pod := &pods[i]
		if pod.DeletionTimestamp != nil {
			continue
		}
		if pod.Status.Phase == corev1.PodSucceeded || pod.Status.Phase == corev1.PodFailed {
			continue
		}
		activePods = append(activePods, pod)
	}

	var (
		observed []ObservedContainer
		problems []string
	)

	for _, exp := range expected {
		expectedRef := exp.ExpectedRepository + ":" + exp.ExpectedTag
		var (
			matchedAny         bool
			matchedImagePods   []string
			hasHealthyInstance bool
		)

		for _, pod := range activePods {
			if !matchesNamespace(exp, pod.Namespace) {
				continue
			}
			statusByName := make(map[string]*corev1.ContainerStatus, len(pod.Status.ContainerStatuses))
			for j := range pod.Status.ContainerStatuses {
				statusByName[pod.Status.ContainerStatuses[j].Name] = &pod.Status.ContainerStatuses[j]
			}
			for _, c := range pod.Spec.Containers {
				if c.Name != exp.ContainerName {
					continue
				}
				matchedAny = true
				st := statusByName[c.Name]
				imageID := ""
				if st != nil {
					imageID = st.ImageID
				}
				if !matchesExpectedImage(c.Image, exp.ExpectedRepository, exp.ExpectedTag) {
					problems = append(problems, fmt.Sprintf(
						"%s: expected %s, got %s/%s (%s): %s (phase=%s)",
						exp.Name, expectedRef, pod.Namespace, pod.Name, c.Name, orNone(c.Image), orNone(string(pod.Status.Phase)),
					))
					continue
				}

				if isRunningContainer(pod, st) {
					hasHealthyInstance = true
				} else {
					matchedImagePods = append(matchedImagePods, fmt.Sprintf(
						"%s/%s (%s): %s (phase=%s, state=%s, imageID=%s)",
						pod.Namespace, pod.Name, c.Name, orNone(c.Image), orNone(string(pod.Status.Phase)), containerStateDesc(st), orNone(imageID),
					))
				}

				observed = append(observed, ObservedContainer{
					ComponentName: exp.Name,
					Namespace:     pod.Namespace,
					PodName:       pod.Name,
					ContainerName: c.Name,
					Image:         c.Image,
					ImageID:       imageID,
					Phase:         pod.Status.Phase,
				})
			}
		}

		if !matchedAny {
			problems = append(problems, fmt.Sprintf(
				"%s: expected %s in %s container %q, but no active container was found",
				exp.Name, expectedRef, namespaceDesc(exp), exp.ContainerName,
			))
		} else if len(matchedImagePods) > 0 && !hasHealthyInstance {
			sort.Strings(matchedImagePods)
			problems = append(problems, fmt.Sprintf(
				"%s: expected running container with %s, but none are running/ready; observed: %s",
				exp.Name, expectedRef, strings.Join(matchedImagePods, "; "),
			))
		}
	}

	if len(problems) > 0 {
		sort.Strings(problems)
		return nil, fmt.Errorf("candidate image verification failed:\n  %s", strings.Join(problems, "\n  "))
	}

	sort.Slice(observed, func(i, j int) bool {
		a, b := observed[i], observed[j]
		switch {
		case a.ComponentName != b.ComponentName:
			return a.ComponentName < b.ComponentName
		case a.Namespace != b.Namespace:
			return a.Namespace < b.Namespace
		case a.PodName != b.PodName:
			return a.PodName < b.PodName
		default:
			return a.ContainerName < b.ContainerName
		}
	})
	return observed, nil
}

func matchesNamespace(exp ExpectedContainer, namespace string) bool {
	if exp.Namespace != "" {
		return namespace == exp.Namespace
	}
	return exp.NamespacePrefix != "" && strings.HasPrefix(namespace, exp.NamespacePrefix)
}

func namespaceDesc(exp ExpectedContainer) string {
	if exp.Namespace != "" {
		return fmt.Sprintf("namespace %q", exp.Namespace)
	}
	return fmt.Sprintf("namespace prefix %q", exp.NamespacePrefix)
}

func matchesExpectedImage(image, expectedRepo, expectedTag string) bool {
	expectedRef := expectedRepo + ":" + expectedTag
	if image == expectedRef {
		return true
	}
	if digest, ok := strings.CutPrefix(image, expectedRef+"@"); ok {
		return digestPattern.MatchString(digest)
	}
	return false
}

func isRunningContainer(pod *corev1.Pod, status *corev1.ContainerStatus) bool {
	if pod == nil || pod.Status.Phase != corev1.PodRunning || status == nil || status.ImageID == "" {
		return false
	}
	return status.Ready || status.State.Running != nil
}

func containerStateDesc(status *corev1.ContainerStatus) string {
	if status == nil {
		return "<none>"
	}
	switch {
	case status.State.Running != nil:
		if status.Ready {
			return "running(ready)"
		}
		return "running(not-ready)"
	case status.State.Waiting != nil:
		if status.State.Waiting.Reason != "" {
			return "waiting(" + status.State.Waiting.Reason + ")"
		}
		return "waiting"
	case status.State.Terminated != nil:
		if status.State.Terminated.Reason != "" {
			return "terminated(" + status.State.Terminated.Reason + ")"
		}
		return "terminated"
	default:
		if status.Ready {
			return "ready"
		}
		return "<none>"
	}
}

func orNone(v string) string {
	if v == "" {
		return "<none>"
	}
	return v
}
