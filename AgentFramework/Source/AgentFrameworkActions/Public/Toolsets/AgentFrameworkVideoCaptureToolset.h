// Copyright 2026 AgentFramework. All Rights Reserved.

#pragma once

#include "CoreMinimal.h"
#include "Misc/Optional.h"
#include "ToolsetRegistry/ToolsetDefinition.h"
#include "AgentFrameworkVideoCaptureToolset.generated.h"

class UAsyncFunctionResultString;

USTRUCT(BlueprintType)
struct FAgentFrameworkVideoCaptureStartResult
{
	GENERATED_BODY()

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	FString SessionId;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	FString OutputDirectory;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	FString CaptureTarget;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	int32 Width = 0;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	int32 Height = 0;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	int32 Fps = 10;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	float MaxDurationSeconds = 30.0f;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	bool bIncludeUI = true;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	bool bIncludeAudio = false;
};

USTRUCT(BlueprintType)
struct FAgentFrameworkVideoCaptureStopResult
{
	GENERATED_BODY()

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	FString SessionId;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	FString VideoPath;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	FString ContactSheetPath;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	FString FramePattern;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	FString AudioPath;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	int32 FrameCount = 0;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	int32 Width = 0;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	int32 Height = 0;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	float ActualFps = 0.0f;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	float DurationSeconds = 0.0f;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	FString EncoderUsed;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	FString Warning;
};

USTRUCT(BlueprintType)
struct FAgentFrameworkVideoCaptureStatusResult
{
	GENERATED_BODY()

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	bool bIsCapturing = false;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	FString SessionId;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	FString CaptureTarget;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	FString OutputDirectory;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	int32 CapturedFrames = 0;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	int32 DroppedFrames = 0;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	float ElapsedSeconds = 0.0f;

	UPROPERTY(BlueprintReadOnly, Category = "AgentFramework|VideoCapture")
	float RemainingSeconds = 0.0f;
};

/**
 * UE 5.9 Native Toolset for bounded PIE and Editor viewport video capture
 * with optional UMG/Slate UI overlay, optional submix audio WAV capture,
 * C++ contact sheet generation, and optional ffmpeg MP4 encoding.
 */
UCLASS(BlueprintType)
class AGENTFRAMEWORKACTIONS_API UAgentFrameworkVideoCaptureToolset : public UToolsetDefinition
{
	GENERATED_BODY()

public:
	/**
	 * Start a bounded viewport video capture session for episodic self-play or scripted verification.
	 * Only one capture session can be active at a time.
	 */
	UFUNCTION(meta = (AICallable, AIAccessMode = "Execute"), Category = "AgentFramework|VideoCapture")
	static FAgentFrameworkVideoCaptureStartResult StartVideoCapture(
		const FString& CaptureTarget = TEXT("Auto"),
		int32 Fps = 10,
		int32 MaxWidth = 640,
		float MaxDurationSeconds = 30.0f,
		bool bIncludeUI = true,
		bool bIncludeAudio = false,
		const FString& OutputName = TEXT(""));

	/**
	 * Stop the active video capture session, flush pending PNG frames and audio WAV,
	 * optionally build a contact sheet JPEG, and encode clip.mp4 via ffmpeg if available.
	 */
	UFUNCTION(meta = (AICallable, AIAccessMode = "Execute"), Category = "AgentFramework|VideoCapture")
	static FAgentFrameworkVideoCaptureStopResult StopVideoCapture(
		bool bEncodeMp4 = true,
		bool bGenerateContactSheet = true,
		int32 ContactSheetColumns = 4,
		int32 ContactSheetMaxTiles = 12,
		bool bKeepFrames = false);

	/**
	 * Inspect status of the active video capture session (if any).
	 */
	UFUNCTION(meta = (AICallable, AIAccessMode = "Read"), Category = "AgentFramework|VideoCapture")
	static FAgentFrameworkVideoCaptureStatusResult GetVideoCaptureStatus();

	/**
	 * One-shot async capture helper: records for DurationSeconds (clamped [0.5, 30.0]),
	 * automatically stops, builds optional contact sheet / MP4, and resolves with serialized
	 * FAgentFrameworkVideoCaptureStopResult JSON.
	 */
	UFUNCTION(meta = (AICallable, AIAccessMode = "Execute"), Category = "AgentFramework|VideoCapture")
	static UAsyncFunctionResultString* CaptureViewportClip(
		float DurationSeconds = 5.0f,
		const FString& CaptureTarget = TEXT("Auto"),
		int32 Fps = 10,
		int32 MaxWidth = 640,
		bool bIncludeUI = true,
		bool bIncludeAudio = false,
		bool bEncodeMp4 = true,
		bool bGenerateContactSheet = true,
		int32 ContactSheetColumns = 4,
		int32 ContactSheetMaxTiles = 12,
		bool bKeepFrames = false,
		const FString& OutputName = TEXT(""));
};
