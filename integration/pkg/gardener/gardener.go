// Copyright 2025 Google LLC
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
	"encoding/json"
	"fmt"
	"os"
	"strings"
	"time"

	authenticationv1alpha1 "github.com/gardener/gardener/pkg/apis/authentication/v1alpha1"
	gardencorev1 "github.com/gardener/gardener/pkg/apis/core/v1"
	gardencorev1beta1 "github.com/gardener/gardener/pkg/apis/core/v1beta1"
	gardenv1beta1constants "github.com/gardener/gardener/pkg/apis/core/v1beta1/constants"
	operatorv1alpha1 "github.com/gardener/gardener/pkg/apis/operator/v1alpha1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/util/wait"
	"k8s.io/apimachinery/pkg/watch"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/kubernetes/scheme"
	"k8s.io/client-go/tools/clientcmd"
	"k8s.io/client-go/util/retry"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	gdchkubernetes "github.com/gardener/gardener-gdc-ci/integration/pkg/kubernetes"
)

const (
	// default expiration time for a generated kubeconfig
	kubeconfigExpiration = 2 * time.Hour
	// ImagePullSecretName is the name of the secret containing the credentials for the Harbor registry.
	ImagePullSecretName = "harbor-registry-secret-name"
)

// NewShootClient creates a watch client to the shoot cluster
func NewShootClient(ctx context.Context, gardenClient client.WithWatch, shootKey client.ObjectKey) (*gdchkubernetes.Clients, error) {
	// Get the raw kubeconfig bytes
	kubeconfigBytes, err := GetShootKubeconfig(ctx, gardenClient, shootKey)
	if err != nil {
		return nil, err // Error is already well-formatted
	}
	// Create a rest.Config directly from kubeconfig bytes.
	clientConfig, err := clientcmd.NewClientConfigFromBytes(kubeconfigBytes)
	if err != nil {
		return nil, fmt.Errorf("failed to create client config from shoot kubeconfig bytes: %w", err)
	}
	shootRESTConfig, err := clientConfig.ClientConfig()
	if err != nil {
		return nil, fmt.Errorf("failed to create REST config from client config: %w", err)
	}

	// Create the watch Client using the REST config.
	shootWatchClient, err := client.NewWithWatch(shootRESTConfig, client.Options{})
	if err != nil {
		return nil, fmt.Errorf("could not create shoot controller-runtime client: %w", err)
	}

	// Create the Clientset
	shootClientset, err := kubernetes.NewForConfig(shootRESTConfig)
	if err != nil {
		return nil, fmt.Errorf("could not create shoot controller-runtime client: %w", err)
	}

	return &gdchkubernetes.Clients{
		WatchClient: shootWatchClient,
		Client:      shootClientset,
		Config:      shootRESTConfig,
	}, nil
}

// CreateImagePullSecret creates a secret in the garden namespace that is used to pull images from the Harbor registry.
func CreateImagePullSecret(ctx context.Context, kubeClient client.WithWatch, credentialData []byte) error {
	if len(credentialData) == 0 {
		return fmt.Errorf("credential data is empty")
	}
	secret := &corev1.Secret{
		ObjectMeta: metav1.ObjectMeta{
			Name:      ImagePullSecretName,
			Namespace: gardenv1beta1constants.GardenNamespace,
		},
	}
	err := retry.RetryOnConflict(retry.DefaultRetry, func() error {
		_, updateErr := controllerutil.CreateOrUpdate(ctx, kubeClient, secret, func() error {
			secret.Labels = map[string]string{
				gardenv1beta1constants.GardenRole: gardenv1beta1constants.GardenRoleHelmPullSecret,
			}
			secret.Type = corev1.SecretTypeDockerConfigJson
			secret.Data = map[string][]byte{
				corev1.DockerConfigJsonKey: credentialData,
			}
			return nil
		})
		return updateErr
	})

	if err != nil {
		return fmt.Errorf("failed to create or update image pull secret %q: %v", secret.Name, err)
	}
	return nil
}

// WaitForShootReconciliation waits for Shoot's reconcilation state to be 'Succeeded'
func WaitForShootReconciliation(ctx context.Context, k8sClient client.WithWatch, shootKey client.ObjectKey, timeout time.Duration) error {
	listOptions := []client.ListOption{
		client.InNamespace(shootKey.Namespace),
		client.MatchingFields{"metadata.name": shootKey.Name},
	}
	startWatchFunc := func() (watch.Interface, error) {
		return k8sClient.Watch(ctx, &gardencorev1beta1.ShootList{}, listOptions...)
	}

	isShootReadyFunc := func(shoot *gardencorev1beta1.Shoot) bool {
		if shoot.Generation != shoot.Status.ObservedGeneration {
			fmt.Printf("Shoot %q/%q: waiting for status to observe generation %d (current observed: %d)...\n",
				shoot.Namespace, shoot.Name, shoot.Generation, shoot.Status.ObservedGeneration)
			return false
		}

		op := shoot.Status.LastOperation
		if op == nil {
			fmt.Printf("Shoot %q/%q: last operation is nil, waiting...\n", shoot.Namespace, shoot.Name)
			return false
		}
		var errorMsgs []string
		for _, e := range shoot.Status.LastErrors {
			errorMsgs = append(errorMsgs, e.Description)
		}
		lastError := strings.Join(errorMsgs, " | ")
		fmt.Printf("Shoot Status %q: Progress %d, LastError: %q\n", op.State, op.Progress, lastError)

		if op.State == gardencorev1beta1.LastOperationStateFailed {
			if shoot.Annotations[gardenv1beta1constants.GardenerOperation] != gardenv1beta1constants.ShootOperationRetry {
				fmt.Printf("Shoot %q/%q is in Failed state, applying retry annotation\n", shoot.Namespace, shoot.Name)

				err := UpdateShoot(ctx, k8sClient, shootKey, func(s *gardencorev1beta1.Shoot) {
					if s.Annotations == nil {
						s.Annotations = make(map[string]string)
					}
					s.Annotations[gardenv1beta1constants.GardenerOperation] = gardenv1beta1constants.ShootOperationRetry
				})

				if err != nil {
					fmt.Printf("Failed to apply retry annotation via UpdateShoot: %v\n", err)
				}
			}
		}

		return op.State == gardencorev1beta1.LastOperationStateSucceeded
	}

	err := gdchkubernetes.WaitForCondition[*gardencorev1beta1.Shoot](
		ctx,
		timeout,
		startWatchFunc,
		isShootReadyFunc,
	)

	if err != nil {
		return fmt.Errorf("shoot '%q' did not get ready in time: %w", shootKey.Name, err)
	}
	return nil
}

// NewGardenClient creates a watch client to the Garden cluster
func NewGardenClient(gardenKubeconfigPath string) (client.WithWatch, error) {
	s := scheme.Scheme
	if err := gardencorev1beta1.AddToScheme(s); err != nil {
		return nil, fmt.Errorf("failed to add gardencorev1beta1 scheme: %w", err)
	}
	if err := gardencorev1.AddToScheme(s); err != nil {
		return nil, fmt.Errorf("failed to add gardencorev1 scheme: %w", err)
	}

	clients, err := gdchkubernetes.NewClients(gardenKubeconfigPath, gdchkubernetes.WithScheme(s))
	if err != nil {
		return nil, fmt.Errorf("failed to create client-go clients from kubeconfig %s: %w", gardenKubeconfigPath, err)
	}
	return clients.WatchClient, nil
}

func pullSecretRef(name string) *corev1.LocalObjectReference {
	if name == "" {
		return nil
	}
	return &corev1.LocalObjectReference{Name: name}
}

// deployExtension is a helper function that deploys a Gardener extension with the given configuration
func DeployExtension(ctx context.Context, gardenClient client.WithWatch, config *ExtensionConfig) error {
	valuesBytes, err := json.Marshal(config.Values)
	if err != nil {
		return fmt.Errorf("failed to marshal values for %s extension: %v", config.Name, err)
	}

	// Create or Update ControllerDeployment
	var lastErr error
	err = wait.PollUntilContextTimeout(ctx, 5*time.Second, 1*time.Minute, true, func(ctx context.Context) (bool, error) {
		controllerDeployment := &gardencorev1.ControllerDeployment{
			ObjectMeta: metav1.ObjectMeta{
				Name: config.Name,
			},
		}
		_, updateErr := controllerutil.CreateOrUpdate(ctx, gardenClient, controllerDeployment, func() error {
			controllerDeployment.Helm = &gardencorev1.HelmControllerDeployment{
				OCIRepository: &gardencorev1.OCIRepository{
					Ref:           config.HelmChartRef,
					PullSecretRef: pullSecretRef(config.ImagePullSecretName),
				},
				Values: &apiextensionsv1.JSON{Raw: valuesBytes},
			}
			return nil
		})
		if updateErr != nil {
			lastErr = updateErr
			return false, nil
		}
		return true, nil
	})

	if err != nil {
		return fmt.Errorf("failed to create or update controller deployment for %s extension: %v (last error: %v)", config.Name, err, lastErr)
	}

	// Create or Update ControllerRegistration
	lastErr = nil
	err = wait.PollUntilContextTimeout(ctx, 5*time.Second, 1*time.Minute, true, func(ctx context.Context) (bool, error) {
		controllerRegistration := &gardencorev1beta1.ControllerRegistration{
			ObjectMeta: metav1.ObjectMeta{
				Name: config.Name,
			},
		}
		_, updateErr := controllerutil.CreateOrUpdate(ctx, gardenClient, controllerRegistration, func() error {
			controllerRegistration.Spec = gardencorev1beta1.ControllerRegistrationSpec{
				Deployment: &gardencorev1beta1.ControllerRegistrationDeployment{
					DeploymentRefs: []gardencorev1beta1.DeploymentRef{
						{
							Name: config.Name,
						},
					},
					Policy: ptr.To(gardencorev1beta1.ControllerDeploymentPolicyAlways),
				},
				Resources: config.Resources,
			}
			return nil
		})
		if updateErr != nil {
			lastErr = updateErr
			return false, nil
		}
		return true, nil
	})

	if err != nil {
		return fmt.Errorf("failed to create or update controller registration for %s extension: %v (last error: %v)", config.Name, err, lastErr)
	}

	return nil
}

// DeployOperatorExtension deploys the extension provider as Extension on runtime cluster.
func DeployOperatorExtension(ctx context.Context, runtimeClusterClient client.WithWatch, config *ExtopConfig) error {
	admissionValuesBytes, err := json.Marshal(config.AdmissionHelmChartValues)
	if err != nil {
		return fmt.Errorf("failed to marshal admission helm chart values for %s extension: %v", config.Name, err)
	}
	extensionProviderHelmChartValuesBytes, err := json.Marshal(config.ExtensionProviderHelmChartValues)
	if err != nil {
		return fmt.Errorf("failed to marshal extension provider helm chart values for %s extension: %v", config.Name, err)
	}
	extensionProviderRuntimeValuesBytes, err := json.Marshal(config.ExtensionProviderRuntimeValues)
	if err != nil {
		return fmt.Errorf("failed to marshal extension provider runtime values for %s extension: %v", config.Name, err)
	}

	// Retry on optimistic concurrency conflicts (409) and transient webhook readiness errors.
	var lastErr error
	err = wait.PollUntilContextTimeout(ctx, 5*time.Second, 1*time.Minute, true, func(ctx context.Context) (bool, error) {
		extopDeployment := &operatorv1alpha1.Extension{
			ObjectMeta: metav1.ObjectMeta{
				Name: config.Name,
			},
		}
		_, updateErr := controllerutil.CreateOrUpdate(ctx, runtimeClusterClient, extopDeployment, func() error {
			extopDeployment.Spec = operatorv1alpha1.ExtensionSpec{
				Deployment: &operatorv1alpha1.Deployment{
					AdmissionDeployment: &operatorv1alpha1.AdmissionDeploymentSpec{
						RuntimeCluster: &operatorv1alpha1.DeploymentSpec{
							Helm: &operatorv1alpha1.ExtensionHelm{
								OCIRepository: &gardencorev1.OCIRepository{
									Ref:           config.AdmissionRuntimeHelmChartRef,
									PullSecretRef: pullSecretRef(config.ImagePullSecretName),
								},
							},
						},
						Values: &apiextensionsv1.JSON{Raw: admissionValuesBytes},
						VirtualCluster: &operatorv1alpha1.DeploymentSpec{
							Helm: &operatorv1alpha1.ExtensionHelm{
								OCIRepository: &gardencorev1.OCIRepository{
									Ref:           config.AdmissionApplicationHelmChartRef,
									PullSecretRef: pullSecretRef(config.ImagePullSecretName),
								},
							},
						},
					},
					ExtensionDeployment: &operatorv1alpha1.ExtensionDeploymentSpec{
						DeploymentSpec: operatorv1alpha1.DeploymentSpec{
							Helm: &operatorv1alpha1.ExtensionHelm{
								OCIRepository: &gardencorev1.OCIRepository{
									Ref:           config.ExtensionProviderHelmChartRef,
									PullSecretRef: pullSecretRef(config.ImagePullSecretName),
								},
							},
						},
						InjectGardenKubeconfig: ptr.To(true),
						RuntimeClusterValues:   &apiextensionsv1.JSON{Raw: extensionProviderRuntimeValuesBytes},
						Values:                 &apiextensionsv1.JSON{Raw: extensionProviderHelmChartValuesBytes},
					},
				},
				Resources: []gardencorev1beta1.ControllerResource{
					{Kind: "Infrastructure", Type: "gdch", Primary: ptr.To(true)},
					{Kind: "ControlPlane", Type: "gdch", Primary: ptr.To(true)},
					{Kind: "Worker", Type: "gdch", Primary: ptr.To(true)},
					{Kind: "BackupEntry", Type: "gdch", Primary: ptr.To(true)},
					{Kind: "BackupBucket", Type: "gdch", Primary: ptr.To(true)},
					{Kind: "DNSRecord", Type: "gdch-dns", Primary: ptr.To(true)},
				},
			}
			return nil
		})
		if updateErr != nil {
			lastErr = updateErr
			return false, nil
		}
		return true, nil
	})
	if err != nil {
		return fmt.Errorf("failed to create or update extop deployment for %s extension: %v (last error: %v)", config.Name, err, lastErr)
	}
	return nil
}

var requiredOperatorExtensionConditions = []gardencorev1beta1.ConditionType{
	operatorv1alpha1.ExtensionInstalled,
	operatorv1alpha1.ExtensionHealthy,
	operatorv1alpha1.ExtensionAdmissionHealthy,
}

// WaitForOperatorExtensionReady polls the operator Extension resource on the runtime cluster until
// its status observes the current generation and the Installed, RuntimeHealthy, and AdmissionHealthy
// conditions are all True.
func WaitForOperatorExtensionReady(ctx context.Context, runtimeClusterClient client.Reader, extensionName string, pollInterval, timeout time.Duration) error {
	if runtimeClusterClient == nil {
		return fmt.Errorf("runtime cluster client must not be nil")
	}
	if extensionName == "" {
		return fmt.Errorf("extension name must not be empty")
	}
	if pollInterval <= 0 {
		pollInterval = 10 * time.Second
	}

	var (
		lastLog    string
		lastStatus string
		lastErr    error
	)

	pollErr := wait.PollUntilContextTimeout(ctx, pollInterval, timeout, true, func(ctx context.Context) (bool, error) {
		ext := &operatorv1alpha1.Extension{}
		if err := runtimeClusterClient.Get(ctx, client.ObjectKey{Name: extensionName}, ext); err != nil {
			lastErr = err
			msg := fmt.Sprintf("get error: %v", err)
			if msg != lastLog {
				lastLog = msg
				fmt.Printf("Operator extension %q status check failed (retrying): %v\n", extensionName, err)
			}
			return false, nil
		}
		lastErr = nil

		statusSummary := formatOperatorExtensionStatus(ext)
		lastStatus = statusSummary

		if operatorExtensionReady(ext) {
			fmt.Printf("Operator extension %q is ready: %s\n", extensionName, statusSummary)
			return true, nil
		}

		if statusSummary != lastLog {
			lastLog = statusSummary
			fmt.Printf("Waiting for operator extension %q: %s\n", extensionName, statusSummary)
		}
		return false, nil
	})
	if pollErr != nil {
		switch {
		case lastErr != nil && lastStatus != "":
			return fmt.Errorf("operator extension %q did not become ready within %s (%w); last get error: %v; last observed state: %s",
				extensionName, timeout, pollErr, lastErr, lastStatus)
		case lastErr != nil:
			return fmt.Errorf("operator extension %q did not become ready within %s (%w); last get error: %v",
				extensionName, timeout, pollErr, lastErr)
		case lastStatus != "":
			return fmt.Errorf("operator extension %q did not become ready within %s (%w); last observed state: %s",
				extensionName, timeout, pollErr, lastStatus)
		default:
			return fmt.Errorf("operator extension %q did not become ready within %s: %w", extensionName, timeout, pollErr)
		}
	}
	return nil
}

func operatorExtensionReady(ext *operatorv1alpha1.Extension) bool {
	if ext == nil || ext.Generation <= 0 || ext.Status.ObservedGeneration < ext.Generation {
		return false
	}
	condByType := make(map[gardencorev1beta1.ConditionType]gardencorev1beta1.Condition, len(ext.Status.Conditions))
	for _, c := range ext.Status.Conditions {
		condByType[c.Type] = c
	}
	for _, reqType := range requiredOperatorExtensionConditions {
		c, ok := condByType[reqType]
		if !ok || c.Status != gardencorev1beta1.ConditionTrue {
			return false
		}
	}
	return true
}

func formatOperatorExtensionStatus(ext *operatorv1alpha1.Extension) string {
	condByType := make(map[gardencorev1beta1.ConditionType]gardencorev1beta1.Condition, len(ext.Status.Conditions))
	for _, c := range ext.Status.Conditions {
		condByType[c.Type] = c
	}
	parts := make([]string, 0, len(requiredOperatorExtensionConditions))
	for _, reqType := range requiredOperatorExtensionConditions {
		c, ok := condByType[reqType]
		if !ok {
			parts = append(parts, fmt.Sprintf("%s=<missing>", reqType))
			continue
		}
		reason := c.Reason
		if reason == "" {
			reason = "<none>"
		}
		message := c.Message
		if message == "" {
			message = "<none>"
		}
		parts = append(parts, fmt.Sprintf("%s=%s(reason=%s, message=%s)", reqType, c.Status, reason, message))
	}
	return fmt.Sprintf("generation=%d observedGeneration=%d conditions=[%s]",
		ext.Generation, ext.Status.ObservedGeneration, strings.Join(parts, "; "))
}

// WaitForControllerDeploymentHelmChart polls a ControllerDeployment on the Virtual Garden cluster
// until its Helm OCI repository ref matches expectedChartRef.
func WaitForControllerDeploymentHelmChart(ctx context.Context, gardenClient client.Reader, deploymentName, expectedChartRef string, pollInterval, timeout time.Duration) error {
	if gardenClient == nil {
		return fmt.Errorf("garden client must not be nil")
	}
	if deploymentName == "" {
		return fmt.Errorf("controller deployment name must not be empty")
	}
	if expectedChartRef == "" {
		return fmt.Errorf("expected chart ref must not be empty")
	}
	if pollInterval <= 0 {
		pollInterval = 5 * time.Second
	}

	var (
		lastLog         string
		lastObservedRef string
		hasObserved     bool
		lastErr         error
	)

	pollErr := wait.PollUntilContextTimeout(ctx, pollInterval, timeout, true, func(ctx context.Context) (bool, error) {
		cd := &gardencorev1.ControllerDeployment{}
		if err := gardenClient.Get(ctx, client.ObjectKey{Name: deploymentName}, cd); err != nil {
			lastErr = err
			msg := fmt.Sprintf("get error: %v", err)
			if msg != lastLog {
				lastLog = msg
				fmt.Printf("ControllerDeployment %q check failed (retrying): %v\n", deploymentName, err)
			}
			return false, nil
		}
		lastErr = nil

		observedRef := "<nil>"
		if cd.Helm != nil && cd.Helm.OCIRepository != nil && cd.Helm.OCIRepository.Ref != nil {
			if *cd.Helm.OCIRepository.Ref == expectedChartRef {
				fmt.Printf("ControllerDeployment %q synced to Helm OCI chart ref %q\n", deploymentName, expectedChartRef)
				return true, nil
			}
			observedRef = fmt.Sprintf("%q", *cd.Helm.OCIRepository.Ref)
		}

		lastObservedRef = observedRef
		hasObserved = true
		msg := fmt.Sprintf("observed=%s", observedRef)
		if msg != lastLog {
			lastLog = msg
			fmt.Printf("Waiting for ControllerDeployment %q Helm OCI chart ref %q (current: %s)\n",
				deploymentName, expectedChartRef, observedRef)
		}
		return false, nil
	})
	if pollErr != nil {
		switch {
		case lastErr != nil && hasObserved:
			return fmt.Errorf("ControllerDeployment %q did not sync to Helm OCI chart ref %q within %s (%w); last get error: %v; last observed ref: %s",
				deploymentName, expectedChartRef, timeout, pollErr, lastErr, lastObservedRef)
		case lastErr != nil:
			return fmt.Errorf("ControllerDeployment %q did not sync to Helm OCI chart ref %q within %s (%w); last get error: %v",
				deploymentName, expectedChartRef, timeout, pollErr, lastErr)
		case hasObserved:
			return fmt.Errorf("ControllerDeployment %q did not sync to Helm OCI chart ref %q within %s (%w); last observed ref: %s",
				deploymentName, expectedChartRef, timeout, pollErr, lastObservedRef)
		default:
			return fmt.Errorf("ControllerDeployment %q did not sync to Helm OCI chart ref %q within %s: %w",
				deploymentName, expectedChartRef, timeout, pollErr)
		}
	}
	return nil
}

// GetShoot retrieves a Shoot object from the Kubernetes cluster.
func GetShoot(ctx context.Context, gardenClient client.WithWatch, objKey client.ObjectKey) (*gardencorev1beta1.Shoot, error) {
	shoot := &gardencorev1beta1.Shoot{}
	if err := gardenClient.Get(ctx, objKey, shoot); err != nil {
		return nil, fmt.Errorf("failed to get shoot Obj %s/%s: %v", objKey.Namespace, objKey.Name, err)
	}
	return shoot, nil
}

// UpdateShoot updates a Shoot resource. It uses controllerutil.CreateOrUpdate to handle potential
// conflicts with other controllers by retrying the operation.
func UpdateShoot(ctx context.Context, gardenClient client.Client, shootKey client.ObjectKey, mutate func(*gardencorev1beta1.Shoot)) error {
	shoot := &gardencorev1beta1.Shoot{
		ObjectMeta: metav1.ObjectMeta{
			Name:      shootKey.Name,
			Namespace: shootKey.Namespace,
		},
	}

	return retry.RetryOnConflict(retry.DefaultRetry, func() error {
		_, err := controllerutil.CreateOrUpdate(ctx, gardenClient, shoot, func() error {
			mutate(shoot)
			return nil
		})
		return err
	})
}

// GetShootKubeconfig requests the admin kubeconfig for a Shoot and returns it as raw bytes.
var GetShootKubeconfig = func(ctx context.Context, gardenClient client.Client, shootKey client.ObjectKey) ([]byte, error) {
	// Create a token request with 2-hour expiration
	tokenRequest := &authenticationv1alpha1.AdminKubeconfigRequest{
		Spec: authenticationv1alpha1.AdminKubeconfigRequestSpec{
			ExpirationSeconds: ptr.To(int64(kubeconfigExpiration.Seconds())),
		},
	}

	shoot := &gardencorev1beta1.Shoot{
		ObjectMeta: metav1.ObjectMeta{
			Namespace: shootKey.Namespace,
			Name:      shootKey.Name,
		},
	}

	// Use the SubResource client to make the adminkubeconfig request
	err := gardenClient.SubResource("adminkubeconfig").Create(ctx, shoot, tokenRequest)
	if err != nil {
		return nil, fmt.Errorf("failed to request adminkubeconfig for shoot %s/%s: %w", shootKey.Namespace, shootKey.Name, err)
	}

	// Get the kubeconfig from the token request status
	kubeconfigBytes := tokenRequest.Status.Kubeconfig
	if len(kubeconfigBytes) == 0 {
		return nil, fmt.Errorf("adminkubeconfig response for shoot %s/%s contained an empty token", shootKey.Namespace, shootKey.Name)
	}

	return kubeconfigBytes, nil
}

// GetShootName returns the Shoot name for a 0-based Shoot index.
// Index 0 returns baseName; index >= 1 returns "<baseName>-<index+1>".
func GetShootName(baseName string, index int) string {
	if index <= 0 {
		return baseName
	}
	return fmt.Sprintf("%s-%d", baseName, index+1)
}

// GetShootParentSubnetName returns the name of the parent subnet for a given commit hash.
func GetShootParentSubnetName(commitHash string) string {
	return fmt.Sprintf("release-subnet-%s", commitHash)
}

// GetShootParentSubnetNameForIndex returns the parent subnet name for a 0-based Shoot index.
// Index 0 returns "release-subnet-<commitHash>"; index >= 1 returns "release-subnet-<commitHash>-<index+1>".
func GetShootParentSubnetNameForIndex(commitHash string, index int) string {
	base := GetShootParentSubnetName(commitHash)
	if index <= 0 {
		return base
	}
	return fmt.Sprintf("%s-%d", base, index+1)
}

// DistributeNodesAcrossZones distributes a Shoot cluster's total node count evenly across its zones.
// Any remainder (total % numZones) is distributed one node per zone starting from index 0.
func DistributeNodesAcrossZones(total int32, numZones int) []int32 {
	if numZones <= 0 || numZones > 10000 {
		return nil
	}
	counts := make([]int32, numZones)
	numZones32 := int32(numZones) // #nosec G115 -- numZones bounded to (0, 10000] above
	base := total / numZones32
	rem := total % numZones32
	for i := 0; i < numZones; i++ {
		counts[i] = base
		if int32(i) < rem { // #nosec G115 -- i < numZones <= 10000
			counts[i]++
		}
	}
	return counts
}

// GetShootKubeconfigPath retrieves the kubeconfig for a given Shoot cluster,
// writes it to a temporary file, and returns the path to the file.
func GetShootKubeconfigPath(ctx context.Context, gardenClient client.Client, shootKey client.ObjectKey) (string, error) {
	kubeconfigData, err := GetShootKubeconfig(ctx, gardenClient, shootKey)
	if err != nil {
		return "", fmt.Errorf("failed to get kubeconfig for shoot %s/%s: %w", shootKey.Namespace, shootKey.Name, err)
	}
	return writeToFile(fmt.Sprintf("%s-kubeconfig-*", shootKey.Name), kubeconfigData)
}

// writeToFile writes the given data to a temporary file with the given pattern
// and returns the path to that file. The file is closed after writing, and if a write error occurs,
// the file is removed.
func writeToFile(pattern string, data []byte) (string, error) {
	tmpFile, err := os.CreateTemp("", pattern)
	if err != nil {
		return "", fmt.Errorf("failed to create temp file: %w", err)
	}

	if _, err := tmpFile.Write(data); err != nil {
		_ = tmpFile.Close()
		_ = os.Remove(tmpFile.Name())
		return "", fmt.Errorf("failed to write to temp file: %w", err)
	}

	if err := tmpFile.Close(); err != nil {
		_ = os.Remove(tmpFile.Name())
		return "", fmt.Errorf("failed to close temp file %s: %w", tmpFile.Name(), err)
	}

	return tmpFile.Name(), nil
}
