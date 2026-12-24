// Copyright 2026 AgentFramework. All Rights Reserved.

#pragma once

#include "CoreMinimal.h"
#include "Containers/Ticker.h"
#include "Templates/Atomic.h"
#include "Toolsets/AgentFrameworkVideoCaptureToolset.h"

class FAgentFrameworkSubmixRecorder;

struct FAgentFrameworkVideoCaptureStartOptions
{
	FString CaptureTarget = TEXT("Auto");
	int32 Fps = 10;
	int32 MaxWidth = 640;
	float MaxDurationSeconds = 30.0f;
	bool bIncludeUI = true;
	bool bIncludeAudio = false;
	bool bStopOnPIEEnd = true;
	FString OutputName;
};

struct FAgentFrameworkVideoCaptureStopOptions
{
	bool bEncodeMp4 = true;
	bool bGenerateContactSheet = true;
	int32 ContactSheetColumns = 4;
	int32 ContactSheetMaxTiles = 12;
	bool bKeepFrames = false;
};

/**
 * Internal singleton manager for tick-paced PIE / Editor viewport video capture.
 * Game-thread controlled; PNG compression and disk I/O run on bounded ThreadPool tasks.
 */
class FAgentFrameworkVideoCaptureSession
{
public:
	static constexpr int32 MinFps = 1;
	static constexpr int32 MaxFps = 30;
	static constexpr int32 MinWidth = 320;
	static constexpr int32 MaxWidthLimit = 1280;
	static constexpr float MinDurationSeconds = 0.5f;
	static constexpr float MaxDurationSecondsLimit = 60.0f;
	static constexpr float MaxClipDurationSeconds = 30.0f;
	static constexpr int32 MaxFramesPerSession = 900;
	static constexpr int32 MaxInFlightWrites = 8;
	static constexpr int32 MaxRetainedSessions = 20;

	static FAgentFrameworkVideoCaptureSession& Get();

	bool StartCapture(
		const FAgentFrameworkVideoCaptureStartOptions& Options,
		FAgentFrameworkVideoCaptureStartResult& OutResult,
		FString& OutError);

	bool StopCapture(
		const FAgentFrameworkVideoCaptureStopOptions& Options,
		FAgentFrameworkVideoCaptureStopResult& OutResult,
		FString& OutError);

	FAgentFrameworkVideoCaptureStatusResult GetStatus() const;

	bool IsCapturing() const { return bIsCapturing; }

	/** Cleanly abort any active capture, unregister delegates/listeners, and flush in-flight writes. */
	void Shutdown();

	static bool IsSafeOutputSlug(const FString& Slug);
	static FIntPoint ComputeEvenScaledSize(int32 SrcWidth, int32 SrcHeight, int32 TargetMaxWidth);

private:
	FAgentFrameworkVideoCaptureSession() = default;
	~FAgentFrameworkVideoCaptureSession();

	FAgentFrameworkVideoCaptureSession(const FAgentFrameworkVideoCaptureSession&) = delete;
	FAgentFrameworkVideoCaptureSession& operator=(const FAgentFrameworkVideoCaptureSession&) = delete;

	bool OnTick(float DeltaTime);
	bool CaptureSingleFrame();
	void OnPrePIEEnded(const bool bIsSimulating);
	void WaitForInFlightWrites(double TimeoutSeconds);
	void DetachAudioRecorder();
	void PruneOldCaptures(const FString& CapturesRootDir) const;

	bool bIsCapturing = false;
	bool bCapturingPIE = false;
	bool bStopOnPIEEnd = true;
	bool bIncludeUI = true;
	bool bIncludeAudio = false;
	bool bWarnedUnfocusedPIE = false;

	FString SessionId;
	FString CaptureTarget;
	FString OutputDirectory;
	FString FramesDirectory;
	FString FramePattern;
	FString AudioPath;

	int32 TargetFps = 10;
	int32 TargetMaxWidth = 640;
	int32 TargetWidth = 0;
	int32 TargetHeight = 0;
	float MaxDurationSeconds = 30.0f;

	double StartTimeSeconds = 0.0;
	double NextCaptureTimeSeconds = 0.0;

	int32 CapturedFrames = 0;
	int32 DroppedFrames = 0;
	TArray<FString> Warnings;

	TAtomic<int32> InFlightWrites{ 0 };
	TAtomic<int32> FailedWrites{ 0 };

	FTSTicker::FDelegateHandle TickerHandle;
	FDelegateHandle PrePIEEndedHandle;

	TSharedPtr<FAgentFrameworkSubmixRecorder, ESPMode::ThreadSafe> AudioRecorder;
	uint32 AudioDeviceId = INDEX_NONE;
};
