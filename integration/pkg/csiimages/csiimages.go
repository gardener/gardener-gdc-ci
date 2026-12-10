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

// Write writes the images to the CSI image digests file.
func Write(path string, images []Image) error {
	data, err := json.MarshalIndent(Report{Images: images}, "", "  ")
	if err != nil {
		return err
	}
	return os.WriteFile(path, append(data, '\n'), 0o644)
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
