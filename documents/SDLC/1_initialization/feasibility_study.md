<div align="center">

# On the Feasibility of an Open Source Image Acquisition Software



Erich Zimmer

On the behalf of the\
*OpenPIV Consortium*

11/25/2026
</div>

## Version History
| Date | Version | Change | 
| --- | --- | --- |
| 11/26/2026 | 0.1.0 | Intitial publishment. |
 
## Table of Contents
 1. Introduction
 2. Project Overview
 3. Solutions
 5. References

## 1. Introduction

### 1.1 Briefing
Throughout many studies over the years, particle image velocimetry (PIV) have been used extensively and with great success. PIV is an optical can contactless measurement technique that estimates the velocity of a fluid through the tracking of illuminated seed particles within that flow. This tracking of particles is often accomplished through the use of one ore more cameras that may or may not be synchronized with a light source. Although the principles of PIV can be quite simple, the costs of acquiring such systems can often be streneous on the budgets of institutions or organizations. Furthermore, commercial providers of PIV systems often engage in a form of vendor-locking where one is heavily tied ot their systems and product line. As such, an effort has been placed to reduce the barrier of entry to PIV through the gradual release of open source PIV systems.

As an initial push to reduce the cost of PIV systems, OpenSync, or the open source/hardware synchronizer, has been developed which provides ample determistic timing control for msot PIV setups with flexiblity on par with most commercial systems. OpenSync contains eight output channels and two input channels which enables the use of this synchronizer in more complicated setups whcih require multiple cameras. While OpenSync includes it's own progressive web app (PWA) and Python package for Python-based workflows, little is done in regards to multiple device management such as handeling multiple cameras and their respective data streams. This can cause a somewhat cumbersome situtation seen in many do-it-yourself (DIY) PIV systems where each component of the system is acting mostly upon itself and it is up to the user to make the system oeprate in a manageable fashion. In an attempt to remove as many operator controls as possible while maintaining ample flexibility for complex experiments, a PIV image acquisition software is being proposed and developed in order to aid the usability of low-cost PIV systems.

### 1.2 Purpose
Commercial PIV software often include the capabilities to contorl hardware and to do so in an effective manner. For instance, LaVision's DaVis software can perform both image acquisition and the processing of PIV data. From the author's point of view, there seems to be a lack of open source and free to use software that can do both beyond perhaps PIVlab which is tied to Optolution's hardware and user support. As such, there is a possibly significant market for the development and use of a stand-alone image acquisition software that is hardware agnostic (e.g., commercial PIV equipment remains compatible). Furthermore, during the author's push to develope a complete open source and open hardware PIV system, an image acquisition software would significantly streamline their PIV experiments by reducing experimental setup overhead. Through this experience, it is assumed that many stand to benefit from the existence of such an image acquisition software.

### 1.3 Objectives
The primary objective of this project is the development of yet more PIV software in an already competitive and possibly saturated market. As it stands, there are many, many commercial and perhaps free PIV software providers that provide access to image acquisition. A rather more significant issue is hardware compatability with an open acquisition software. Commercial providers often lock users into their own ecosystem which vastly simplifies the support required for their PIV ystsems. An open source and open hardware image acquisition does not have such luck and would need to support a wide variety of laboratory equipment in order satisfiy its' duties. This includes support for multiple synchronisers (not only OpenSync), and industrial cameras that can be used as substitutions to PIV cameras (although support for PIV cameras is warrented). These issues, however, appear to be rather minimal compared to the PIV systems the author has seen thrown together at labs  that cannot afford a complete commercial system. 

### 1.4 Scope
The scope of the project is to provide a software that allows for the control and acquisition of images within a PIV system. The PIV system may be part of a commercial system or devices thrown together in a DIY fashion. The goal is to produce a software that is agnostic to the hardware it controls which would allow for not only the author to benefit from its abstraction of setup configurations, but perhaps other institutions and organization who lack funding for complete commercial PIV systems.

## 2. Project Overview

### 2.1 Operational Details
This project aims towards the design and implementation of a software to fascilitate the control of low-cost or commercial hardware used within a PIV setup. The project is currently privately funded in whole by Erich Zimmer (the author of this project) and all responsibilities for the design, implementation, and validation of any software produced during this project would fall upon this person. To fascilitate expedited progress, a custom Codex harness dedicated towards engineering design and code repositories was designed and implemented. Since Codex will be running on OpenAI's services using the GPT-6.2 Astra model, 30,000 Codex credits have been allocated at no cost to the author.

### 2.2 Project Schedule

| Date | Event |
| --- | --- |
| 11/26/2026 | Initial architectural design. |
| 11/30/2026 | Initial prototype design |
| 12/05/2026 | Beta release and demonstration. |
| 12/12/2026 | Preliminary report and public announcement of software. |

## 3. Solutions

### 3.1 Previous Solutions
Many of the PIV systems the author have seen using low cost hardware or without the use or costly commercial software revolved around simply programming digital delay/pulse generators and handling the image data and timing manually. For instance, one can connect the input trigger of a camera to an Arduino or similarly low-cost platform for microcontrollers which provides most of the necessary timing needed perform basic PIV experiments. In order to store images acquired from a camera, the images are simply streamed to a computer (often via USB interface) and manually organized and processed as needed.

Another solution previously seen by the author is the continued use of old and unsupported PIV systems. These systems often incorporate legacy software and components which no longer recieve updated from their respective commercial vendor. While these systems may still be oeprational, they are often cumbersome to operate and suffer frequent software or hardware issues.

### 3.2 Proposed Solution
The proposed solution is based on the principle of an open source and hardware agnostic image acquisition software. By leveraging a set of guidelines and rules that govern how hardware is controlled, a software interface can be produced which allows almost any hardware to interface with the proposed acquisition through an adapter layer. These adapters are the backbone of how the software would oeprate. Adapters describe how a device can be discovered, communicated, configured, and operated. To fascilitate the streamlining of configuring devices, an additional layer is added ontop of adapters which store device configurations: profiles. Each camera, pumped/diode light source, and synchronizer can be described by a simple configuration profile. This allows for repeatable configurations of cameras and illumination sources among multiple devices. Finally, multiple adapters and profiles can be used simultaneously which allows for different cameras to be used within the same experiment.

In regards to cameras, many industrial-grade cameras have been personally seen and used by the author with great success. Industrial-grade cameras often employ some sort of unified interface such as GenICam. By employing a GenICam adapter and files that describe a particular vendor of cameras, the discovery and configuration of many different vendors can be supported with little engineering overhead beyond image streaming and handeling which unfortunately often requires the camera vendor's software development kits (SDKs). However, this broad compatibility for device discovery and configuration nonetheless is expected to be of substantial benefit on supporting agnostic hardware compatibility.

### 3.3 Alternative Solutions
Alternative solutions have not been planned and are not expected to be investigated. Previous solutions have been discussed in the aforementioned section convering such topic. As such, the author will not divest much time in this topic.

## 4. References
 Forgot to add citations to referenced websites, so I will add that later since I am typign this using Vim.