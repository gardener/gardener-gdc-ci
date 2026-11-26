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

// Package csiimages records the image digests of the CSI images that ran in the
// tested Shoot, so that a release can pin exactly the images it certified.
package csiimages

import (
	"encoding/json"
	"fmt"
	"os"
	"regexp"
	"sort"
	"strings"

	corev1 "k8s.io/api/core/v1"

	"github.com/gardener/gardener-gdc-ci/integration/pkg/config"
)

var digestPattern = regexp.MustCompile(`^sha256:[0-9a-f]{64}$`)

// Image is one CSI image of the extension's image vector.
type Image struct {
	// Name is the name of the image in the extension's imagevector/images.yaml.
	Name string `json:"name"`
	// Repository is the repository the tested Shoot pulled the image from.
	Repository string `json:"repository"`
	// Tag is the image tag without a digest.
	Tag string `json:"tag"`
	// Digest is the sha256 digest of the image.
	Digest string `json:"digest,omitempty"`
}

// Report is the content of the CSI image digests file.
type Report struct {
	Images []Image `json:"images"`
}

// Expected returns the CSI images of the pipeline configuration under their image
// vector names. A tag may already carry a digest ("<tag>@sha256:<hex>").
func Expected(cfg *config.CSIImagesConfig) ([]Image, error) {
	if cfg == nil {
		return nil, fmt.Errorf("gardener.csiImages is not configured")
	}
	configured := []struct {
		name  string
		image *config.ImageConfig
	}{
		{"csi-driver", cfg.CSIDriver},
		{"csi-provisioner", cfg.CSIProvisioner},
		{"csi-attacher", cfg.CSIAttacher},
		{"csi-resizer", cfg.CSIResizer},
		{"csi-snapshotter", cfg.CSISnapshotter},
		{"csi-snapshot-controller", cfg.CSISnapshotController},
		{"csi-liveness-probe", cfg.CSILivenessProbe},
		{"csi-node-driver-registrar", cfg.CSINodeDriverRegistrar},
	}

	images := make([]Image, 0, len(configured))
	for _, c := range configured {
		if c.image == nil || c.image.Repository == "" || c.image.Tag == "" {
			return nil, fmt.Errorf("gardener.csiImages has no repository and tag for %s", c.name)
		}
		tag, digest, pinned := strings.Cut(c.image.Tag, "@")
		if tag == "" {
			return nil, fmt.Errorf("gardener.csiImages has no tag for %s: %q", c.name, c.image.Tag)
		}
		if pinned && !digestPattern.MatchString(digest) {
			return nil, fmt.Errorf("gardener.csiImages has an invalid digest for %s: %q", c.name, c.image.Tag)
		}
		images = append(images, Image{Name: c.name, Repository: c.image.Repository, Tag: tag, Digest: digest})
	}
	return images, nil
}

// Resolve returns the expected images with the digests that the containers of the
// given pods run. It fails if an expected image runs in none of the pods, runs with
// different digests, or runs with a digest other than the configured one.
//
// Only an image ID that names the configured repository counts. A node that already
// holds the same image under another name reports that name and its digest, which the
// configured repository may not serve.
func Resolve(expected []Image, pods []corev1.Pod) ([]Image, error) {
	observed := make(map[string]string, len(expected))   // image name -> digest
	observedIn := make(map[string]string, len(expected)) // image name -> pod/container
	otherName := make(map[string]string, len(expected))  // image name -> image ID under another name
	var problems []string

	for i := range pods {
		pod := &pods[i]
		containerImages := make(map[string]string)
		for _, c := range pod.Spec.InitContainers {
			containerImages[c.Name] = c.Image
		}
		for _, c := range pod.Spec.Containers {
			containerImages[c.Name] = c.Image
		}

		statuses := append([]corev1.ContainerStatus{}, pod.Status.InitContainerStatuses...)
		statuses = append(statuses, pod.Status.ContainerStatuses...)
		for _, status := range statuses {
			image, found := matchImage(expected, containerImages[status.Name])
			if !found || status.ImageID == "" {
				continue
			}
			where := fmt.Sprintf("%s/%s (container %s)", pod.Namespace, pod.Name, status.Name)
			repository, digest, err := splitImageID(status.ImageID)
			if err != nil {
				problems = append(problems, fmt.Sprintf("%s: %s: %v", image.Name, where, err))
				continue
			}
			if repository != image.Repository {
				otherName[image.Name] = fmt.Sprintf("%s reports %s", where, status.ImageID)
				continue
			}
			if previous, seen := observed[image.Name]; seen && previous != digest {
				problems = append(problems, fmt.Sprintf("%s: runs with %s in %s but with %s in %s",
					image.Name, previous, observedIn[image.Name], digest, where))
				continue
			}
			observed[image.Name] = digest
			observedIn[image.Name] = where
		}
	}

	resolved := make([]Image, 0, len(expected))
	for _, image := range expected {
		digest, seen := observed[image.Name]
		switch {
		case !seen && otherName[image.Name] != "":
			problems = append(problems, fmt.Sprintf("%s: no running container reports a digest of %s; %s",
				image.Name, image.Repository, otherName[image.Name]))
		case !seen:
			problems = append(problems, fmt.Sprintf("%s: no running container uses %s:%s", image.Name, image.Repository, image.Tag))
		case image.Digest != "" && image.Digest != digest:
			problems = append(problems, fmt.Sprintf("%s: configured digest %s but %s runs %s",
				image.Name, image.Digest, observedIn[image.Name], digest))
		}
		image.Digest = digest
		resolved = append(resolved, image)
	}

	if len(problems) > 0 {
		sort.Strings(problems)
		return nil, fmt.Errorf("cannot determine the digests of the tested CSI images:\n  %s", strings.Join(problems, "\n  "))
	}
	return resolved, nil
}

// Describe returns what the given pods report about the containers of the expected
// images, one line per container, sorted by namespace, pod and container. It explains
// a failed Resolve: a container may carry another image reference than the configured
// one, or may not have started yet.
//
// A container is described if its image, its status image or its image ID names the
// repository of an expected image or the same image name under another registry path,
// or if it shares a pod with such a container. A line holds the namespace, name, phase
// and node of the pod and the name, image, status image, image ID, state and restart
// count of the container, and nothing else of the pod.
//
// If no container is described, the result says so and counts the pods of every
// namespace. The namespaces that were listed can be given, so that a namespace without
// pods is counted too. The result is never empty.
func Describe(expected []Image, pods []corev1.Pod, namespaces ...string) string {
	imageNames := make(map[string]bool, len(expected))
	for _, image := range expected {
		if name := imageName(image.Repository); name != "" {
			imageNames[name] = true
		}
	}

	podCount := make(map[string]int, len(namespaces))
	for _, namespace := range namespaces {
		podCount[namespace] = 0
	}
	var described []containerDescription
	for i := range pods {
		podCount[pods[i].Namespace]++
		if containers, relevant := describePod(&pods[i], imageNames); relevant {
			described = append(described, containers...)
		}
	}

	if len(described) == 0 {
		counted := make([]string, 0, len(podCount))
		for namespace, count := range podCount {
			counted = append(counted, fmt.Sprintf("%s=%d", namespace, count))
		}
		sort.Strings(counted)
		return "no container refers to the repository of an expected CSI image; pods per namespace: " +
			orNone(strings.Join(counted, ", "))
	}

	sort.Slice(described, func(i, j int) bool {
		a, b := described[i], described[j]
		switch {
		case a.namespace != b.namespace:
			return a.namespace < b.namespace
		case a.pod != b.pod:
			return a.pod < b.pod
		case a.initContainer != b.initContainer:
			return a.initContainer
		case a.name != b.name:
			return a.name < b.name
		}
		return a.line < b.line
	})
	lines := make([]string, 0, len(described))
	for _, container := range described {
		lines = append(lines, container.line)
	}
	return strings.Join(lines, "\n")
}

// containerDescription is the line that Describe prints for a container, with the
// keys the lines are sorted by.
type containerDescription struct {
	namespace, pod, name string
	initContainer        bool
	line                 string
}

// describePod describes the containers of a pod. The pod is relevant if one of its
// containers refers to a repository that ends in one of the given image names.
func describePod(pod *corev1.Pod, imageNames map[string]bool) (containers []containerDescription, relevant bool) {
	statuses := make(map[string]*corev1.ContainerStatus)
	for i := range pod.Status.InitContainerStatuses {
		statuses[pod.Status.InitContainerStatuses[i].Name] = &pod.Status.InitContainerStatuses[i]
	}
	for i := range pod.Status.ContainerStatuses {
		statuses[pod.Status.ContainerStatuses[i].Name] = &pod.Status.ContainerStatuses[i]
	}

	describe := func(specs []corev1.Container, initContainer bool) {
		kind := "container"
		if initContainer {
			kind = "init-container"
		}
		for _, spec := range specs {
			var statusImage, imageID, state, restarts string
			if status := statuses[spec.Name]; status != nil {
				statusImage, imageID = status.Image, status.ImageID
				state = containerState(status.State)
				restarts = fmt.Sprint(status.RestartCount)
			}
			for _, ref := range []string{spec.Image, statusImage, imageID} {
				relevant = relevant || imageNames[imageName(repositoryOf(ref))]
			}
			containers = append(containers, containerDescription{
				namespace:     pod.Namespace,
				pod:           pod.Name,
				name:          spec.Name,
				initContainer: initContainer,
				line: fmt.Sprintf("%s/%s phase=%s node=%s %s=%s image=%s statusImage=%s imageID=%s state=%s restarts=%s",
					pod.Namespace, pod.Name, orNone(string(pod.Status.Phase)), orNone(pod.Spec.NodeName), kind, spec.Name,
					orNone(spec.Image), orNone(statusImage), orNone(imageID), orNone(state), orNone(restarts)),
			})
		}
	}
	describe(pod.Spec.InitContainers, true)
	describe(pod.Spec.Containers, false)
	return containers, relevant
}

// Write writes the images to the CSI image digests file.
func Write(path string, images []Image) error {
	data, err := json.MarshalIndent(Report{Images: images}, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, append(data, '\n'), 0o600)
}

// matchImage returns the expected image that a container image reference points to.
func matchImage(expected []Image, containerImage string) (Image, bool) {
	if containerImage == "" {
		return Image{}, false
	}
	for _, image := range expected {
		ref := image.Repository + ":" + image.Tag
		if containerImage == ref || (image.Digest != "" && containerImage == ref+"@"+image.Digest) {
			return image, true
		}
	}
	return Image{}, false
}

// repositoryOf returns the repository of an image reference or of an image ID: the
// reference without a "<runtime>://" prefix, without a digest and without a tag. The
// ID of a local image ("sha256:<hex>") names no repository.
func repositoryOf(ref string) string {
	if _, rest, found := strings.Cut(ref, "://"); found {
		ref = rest
	}
	ref, _, _ = strings.Cut(ref, "@")
	if strings.HasPrefix(ref, "sha256:") {
		return ""
	}
	// A colon before the last slash is the port of the registry, not a tag.
	if colon := strings.LastIndex(ref, ":"); colon > strings.LastIndex(ref, "/") {
		ref = ref[:colon]
	}
	return ref
}

// imageName returns the last path segment of a repository.
func imageName(repository string) string {
	return repository[strings.LastIndex(repository, "/")+1:]
}

// containerState returns the state of a container with the reason it waits or
// terminated for, and nothing if the container reports no state.
func containerState(state corev1.ContainerState) string {
	withReason := func(name, reason string) string {
		if reason == "" {
			return name
		}
		return name + "(" + reason + ")"
	}
	switch {
	case state.Running != nil:
		return "running"
	case state.Waiting != nil:
		return withReason("waiting", state.Waiting.Reason)
	case state.Terminated != nil:
		return withReason("terminated", state.Terminated.Reason)
	}
	return ""
}

// orNone returns the value, or a placeholder for an empty one.
func orNone(value string) string {
	if value == "" {
		return "<none>"
	}
	return value
}

// splitImageID returns the repository and the digest of a container status image ID
// ("<repository>@sha256:<hex>"). An image ID without a repository is the ID of the
// local image, not a digest that can be pulled, and is rejected.
func splitImageID(imageID string) (repository, digest string, err error) {
	at := strings.LastIndex(imageID, "@")
	if at < 0 {
		return "", "", fmt.Errorf("image ID %q is not a repository digest", imageID)
	}
	repository, digest = imageID[:at], imageID[at+1:]
	if !digestPattern.MatchString(digest) {
		return "", "", fmt.Errorf("image ID %q has an invalid digest", imageID)
	}
	return repository, digest, nil
}
