## Version History
| Date | Version | Change | 
| --- | --- | --- |
| 11/26/2026 | 0.1.0 | Intitial publishment. |


## 1. Introduction
This document covers the planning and implementation phase for the proposed acquisition software, here dubbed OpenCapture. OpenCapture is a proposed hardware agnostic image acquisition software to facilitate the operation of a low-cost PIV system using non-traditional PIV devices. In order to facilitate the design and implementation of such a software, a custom agentic harness written for Codex has been engineered and will be discussed in this section in brief along with the planning that went into the project.

## 2 Agentic Harness
## 2.1 Brief Implementation Overview
To expedite the process of design and implementing complex and specialized software, a custom agentic harness was created based on the principles of Agile management. The overall architecture of the harness utilizes unique identifiers for each agent and task to enable thorough auditing of agentic workflows. Additionally, a set of agent skills were designed and written such that the agents maintain reliable behavior and follow best coding standards. The complete system enables the development of complex software with reliability on par with the author and at times exceeding them. 

## 2.2 Agentic Engineering
In traditional programming, human operators are typically the sole proprietor of the software design and implementation. While this has a long standing history of producing high quality and long lasting software, this traditional programming often comes at the expense of human time and long working hours. In the case of the OpenCapture project, a sole developer is tasked with quickly erecting an acquisition software so they, among others, can streamline the experimental process of acquiring images to be analyzed. As such, a form of agentic coding will be used to expedite this process of producing a final product.

The design and programming paradigm that will be used in this project is coined human-supervised, specification-driven agentic software development. In essence, it is a human-in-the-loop development process with multi agent orchestration to better facilitate the production of high quality code. By handing the agentic harness a project scope and it's intended output, a human operator and agentic pipeline can iterate over until satisfied with the improved design and implementation. From the author's experience on test runs, this style of agentic programming often produces code that is indistinguishable with hand-written code while being significantly faster to produce. As such, this is the intended path that will be pursued in the design and implementation of the OpenCapture software.

## 3. Planned Work and Deliverables
## 3.1 Project and Device Management
The paper sketches and UI renderings prepared for OpenCapture will form the basis of a browser interface for experimental project management, device assignment, and acquisition control. Each project will retain the assigned cameras and synchronizer along with the acquisition settings. Saving these settings with the project will allow the same equipment configuration to be reused for subsequent runs.

Device discovery, configuration, and communication will be handled through adapters. Profiles will hold settings that can be reused across experiments, such as the input on a particular camera model used for external triggering. Initial hardware support will include Basler industrial cameras and the OpenSync synchronizer. A project will support the assignment of multiple cameras, including cameras of different types used in the same experiment.

## 3.2 Image Acquisition and Beta Release
For each acquisition, OpenCapture will configure the assigned cameras and provide the timing settings to the synchronizer. The synchronizer will generate the hardware triggers, and OpenCapture will collect the resulting images. The planned acquisition modes include single exposure, double exposure, and autocorrelation. In a double-exposure acquisition, the two images will be identified by their pair number and their A or B designation. The images are planned to be stored as TIFF files within the experiment project. Each run will also retain a record of the camera identities, exposure settings, and applicable interframe time. This will associate each set of images with the settings used to acquire it as the project is used for subsequent runs.

## 4. Resources and Dependencies
## 4.1 Development Resources
The project will be carried out by the author using the Codex allocation described earlier in the feasibility study. Around 30,000 Codex credits have been allocated to the project at no expense to the author which will be used by the agentic harness. Finally, some basic test equipment such as an OpenSync synchronizer and basler camera will be set aside for testing throughout the development process.

## 4.2 Software Dependencies
Dependencies is a topic of substantial debate. Many believe in writing everything themselves while others would like to avoid "re-inventing the wheel". In the case of OpenCapture, dependency management is a very real issue and significant concern. If OpenCapture is to be deployed on institutional premises, dependency audits and control become a significant contributing factor to software development due to security concerns.

For the initial software, forseable dependencies already include Flask (web app UI handelling), PyYAML (repeatable configuration handeling), GenICam interface dependencies, and the selected manufacturer’s driver and acquisition library. During iterative implementation and testing of the OpenCapture software, more dependencies are to be expected although limited in such a way to not increase possible attack surfaces from dependency supply chain attacks. Nonetheless, depedency audits are to be expected and will be performed by the author to ensure security and safety compliance in the workspace.

## 5. Verification and Acceptance
## 5.1 Software Verification
During the development of OpenCapture, the harness will be used to test the software with sample projects, simulated devices, and known image sets. For instance, a project can be created with a given set of camera assignments and acquisition settings, saved, and reopened to determine whether those settings have been retained. Iterations on the user interface using paper sketches and generated iamge renderings would also be performed in order to conceptualize an optimal graphical layout. Once implemented, basic UI functionality and configurations would be tested in order to ensure proper functionality and alignment with the intended goals of the project.

## 5.2 Acceptance of the Beta
In the case of OpenCapture, one of the main reasons for developing the software is to reduce the work required to repeat an experiment. In the case for the beta software, it would be highly ideal that the software satisfies these premises including experimental project management. As a final test, a two camera setup for planar PIV is planned to be performed where each camera is of a different type. By performing such a test, most, if not all, implemented features and utilities will be tested and demonstrated in a functional manner if successful.


p.s., also written in Vim :)