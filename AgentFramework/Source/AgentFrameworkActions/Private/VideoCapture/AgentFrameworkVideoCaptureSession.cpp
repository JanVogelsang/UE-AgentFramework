// Copyright 2026 AgentFramework. All Rights Reserved.

#include "VideoCapture/AgentFrameworkVideoCaptureSession.h"
#include "AgentFrameworkCoreModule.h"
#include "Async/Async.h"
#include "AudioDevice.h"
#include "AudioDeviceManager.h"
#include "Editor.h"
#include "EditorViewportClient.h"
#include "Engine/Engine.h"
#include "Engine/GameViewportClient.h"
#include "Engine/World.h"
#include "Framework/Application/SlateApplication.h"
#include "HAL/FileManager.h"
#include "HAL/PlatformMisc.h"
#include "HAL/PlatformProcess.h"
#include "HAL/PlatformTime.h"
#include "IImageWrapperModule.h"
#include "ImageCore.h"
#include "ISubmixBufferListener.h"
#include "LevelEditorViewport.h"
#include "Misc/App.h"
#include "Misc/DateTime.h"
#include "Misc/FileHelper.h"
#include "Misc/Guid.h"
#include "Misc/Paths.h"
#include "Misc/ScopeLock.h"
#include "Modules/ModuleManager.h"
#include "SEditorViewport.h"
#include "Sound/SoundSubmix.h"
#include "UnrealClient.h"
#include "Widgets/SViewport.h"
#include "Widgets/SWindow.h"

namespace AgentFrameworkVideoCaptureInternal
{
	static int32 MakeEvenDim(int32 Value)
	{
		return FMath::Max(2, Value & ~1);
	}

	static void BilinearDownscaleBGRA8(
		const TArray<FColor>& Src,
		int32 SrcW,
		int32 SrcH,
		TArray<FColor>& Dst,
		int32 DstW,
		int32 DstH)
	{
		Dst.SetNumUninitialized(DstW * DstH);
		if (SrcW == DstW && SrcH == DstH)
		{
			FMemory::Memcpy(Dst.GetData(), Src.GetData(), SrcW * SrcH * sizeof(FColor));
			return;
		}

		const float ScaleX = static_cast<float>(SrcW) / static_cast<float>(DstW);
		const float ScaleY = static_cast<float>(SrcH) / static_cast<float>(DstH);

		for (int32 y = 0; y < DstH; ++y)
		{
			const float SrcYf = (static_cast<float>(y) + 0.5f) * ScaleY - 0.5f;
			const int32 Y0 = FMath::Clamp(FMath::FloorToInt(SrcYf), 0, SrcH - 1);
			const int32 Y1 = FMath::Clamp(Y0 + 1, 0, SrcH - 1);
			const float Fy = FMath::Clamp(SrcYf - static_cast<float>(Y0), 0.0f, 1.0f);
			const float OneMinusFy = 1.0f - Fy;

			for (int32 x = 0; x < DstW; ++x)
			{
				const float SrcXf = (static_cast<float>(x) + 0.5f) * ScaleX - 0.5f;
				const int32 X0 = FMath::Clamp(FMath::FloorToInt(SrcXf), 0, SrcW - 1);
				const int32 X1 = FMath::Clamp(X0 + 1, 0, SrcW - 1);
				const float Fx = FMath::Clamp(SrcXf - static_cast<float>(X0), 0.0f, 1.0f);
				const float OneMinusFx = 1.0f - Fx;

				const FColor& C00 = Src[Y0 * SrcW + X0];
				const FColor& C10 = Src[Y0 * SrcW + X1];
				const FColor& C01 = Src[Y1 * SrcW + X0];
				const FColor& C11 = Src[Y1 * SrcW + X1];

				const float W00 = OneMinusFx * OneMinusFy;
				const float W10 = Fx * OneMinusFy;
				const float W01 = OneMinusFx * Fy;
				const float W11 = Fx * Fy;

				FColor Out;
				Out.R = static_cast<uint8>(FMath::Clamp(FMath::RoundToInt(C00.R * W00 + C10.R * W10 + C01.R * W01 + C11.R * W11), 0, 255));
				Out.G = static_cast<uint8>(FMath::Clamp(FMath::RoundToInt(C00.G * W00 + C10.G * W10 + C01.G * W01 + C11.G * W11), 0, 255));
				Out.B = static_cast<uint8>(FMath::Clamp(FMath::RoundToInt(C00.B * W00 + C10.B * W10 + C01.B * W01 + C11.B * W11), 0, 255));
				Out.A = 255;
				Dst[y * DstW + x] = Out;
			}
		}
	}

	static FLevelEditorViewportClient* PickPerspectiveEditorViewport()
	{
		if (GCurrentLevelEditingViewportClient && GCurrentLevelEditingViewportClient->IsPerspective() && GCurrentLevelEditingViewportClient->Viewport)
		{
			return GCurrentLevelEditingViewportClient;
		}
		if (GEditor)
		{
			for (FLevelEditorViewportClient* VC : GEditor->GetLevelViewportClients())
			{
				if (VC && VC->IsPerspective() && VC->Viewport)
				{
					return VC;
				}
			}
		}
		return nullptr;
	}

	static bool WritePcm16WavFile(
		const FString& FilePath,
		const TArray<int16>& Samples,
		int32 NumChannels,
		int32 SampleRate,
		FString& OutError)
	{
		if (Samples.Num() == 0 || NumChannels <= 0 || SampleRate <= 0)
		{
			OutError = TEXT("No audio samples captured.");
			return false;
		}

		const uint32 DataSize = static_cast<uint32>(Samples.Num()) * sizeof(int16);
		const uint32 ByteRate = static_cast<uint32>(SampleRate * NumChannels * sizeof(int16));
		const uint16 BlockAlign = static_cast<uint16>(NumChannels * sizeof(int16));
		const uint16 BitsPerSample = 16;
		const uint16 AudioFormat = 1; // PCM
		const uint16 ChannelsU16 = static_cast<uint16>(NumChannels);
		const uint32 SampleRateU32 = static_cast<uint32>(SampleRate);
		const uint32 FmtChunkSize = 16;
		const uint32 RiffChunkSize = 36 + DataSize;

		TArray<uint8> Bytes;
		Bytes.Reserve(44 + static_cast<int32>(DataSize));
		auto AppendRaw = [&Bytes](const void* Ptr, int32 Size)
		{
			const int32 Offset = Bytes.AddUninitialized(Size);
			FMemory::Memcpy(Bytes.GetData() + Offset, Ptr, Size);
		};

		AppendRaw("RIFF", 4);
		AppendRaw(&RiffChunkSize, 4);
		AppendRaw("WAVE", 4);
		AppendRaw("fmt ", 4);
		AppendRaw(&FmtChunkSize, 4);
		AppendRaw(&AudioFormat, 2);
		AppendRaw(&ChannelsU16, 2);
		AppendRaw(&SampleRateU32, 4);
		AppendRaw(&ByteRate, 4);
		AppendRaw(&BlockAlign, 2);
		AppendRaw(&BitsPerSample, 2);
		AppendRaw("data", 4);
		AppendRaw(&DataSize, 4);
		AppendRaw(Samples.GetData(), static_cast<int32>(DataSize));

		if (!FFileHelper::SaveArrayToFile(Bytes, *FilePath))
		{
			OutError = FString::Printf(TEXT("Failed to write audio WAV file to '%s'."), *FilePath);
			return false;
		}
		return true;
	}

	static FString FindFfmpegExecutable()
	{
		const FString EnvPath = FPlatformMisc::GetEnvironmentVariable(TEXT("AGENTFRAMEWORK_FFMPEG_PATH")).TrimStartAndEnd();
		if (!EnvPath.IsEmpty() && FPaths::FileExists(EnvPath))
		{
			return EnvPath;
		}

		const FString PathVar = FPlatformMisc::GetEnvironmentVariable(TEXT("PATH"));
#if PLATFORM_WINDOWS
		const TCHAR* ExeName = TEXT("ffmpeg.exe");
		const TCHAR* Sep = TEXT(";");
#else
		const TCHAR* ExeName = TEXT("ffmpeg");
		const TCHAR* Sep = TEXT(":");
#endif
		TArray<FString> PathEntries;
		PathVar.ParseIntoArray(PathEntries, Sep, true);
		for (FString Dir : PathEntries)
		{
			Dir.TrimStartAndEndInline();
			if (Dir.IsEmpty())
			{
				continue;
			}
			const FString Candidate = FPaths::Combine(Dir, ExeName);
			if (FPaths::FileExists(Candidate))
			{
				return Candidate;
			}
		}
		return FString();
	}

	static bool RunFfmpegEncode(
		const FString& FfmpegPath,
		const FString& FramePattern,
		const FString& AudioPath,
		float EncodeFps,
		const FString& OutputMp4,
		double TimeoutSeconds,
		FString& OutError)
	{
		FString Args = FString::Printf(TEXT("-y -framerate %.3f -i \"%s\""), FMath::Max(1.0f, EncodeFps), *FramePattern);
		if (!AudioPath.IsEmpty() && FPaths::FileExists(AudioPath))
		{
			Args += FString::Printf(TEXT(" -i \"%s\" -c:a aac -shortest"), *AudioPath);
		}
		Args += FString::Printf(TEXT(" -c:v libx264 -pix_fmt yuv420p -movflags +faststart \"%s\""), *OutputMp4);

		void* ReadPipe = nullptr;
		void* WritePipe = nullptr;
		if (!FPlatformProcess::CreatePipe(ReadPipe, WritePipe))
		{
			OutError = TEXT("Failed to create pipes for ffmpeg process.");
			return false;
		}

		FProcHandle Proc = FPlatformProcess::CreateProc(
			*FfmpegPath,
			*Args,
			/*bLaunchDetached=*/false,
			/*bLaunchHidden=*/true,
			/*bLaunchReallyHidden=*/true,
			nullptr,
			0,
			nullptr,
			WritePipe);

		if (!Proc.IsValid())
		{
			FPlatformProcess::ClosePipe(ReadPipe, WritePipe);
			OutError = FString::Printf(TEXT("Failed to launch ffmpeg at '%s'."), *FfmpegPath);
			return false;
		}

		FString CombinedOutput;
		const double Deadline = FPlatformTime::Seconds() + TimeoutSeconds;
		bool bTimedOut = false;
		while (FPlatformProcess::IsProcRunning(Proc))
		{
			CombinedOutput += FPlatformProcess::ReadPipe(ReadPipe);
			if (FPlatformTime::Seconds() >= Deadline)
			{
				FPlatformProcess::TerminateProc(Proc, true);
				bTimedOut = true;
				break;
			}
			FPlatformProcess::Sleep(0.05f);
		}
		CombinedOutput += FPlatformProcess::ReadPipe(ReadPipe);

		int32 ReturnCode = -1;
		FPlatformProcess::GetProcReturnCode(Proc, &ReturnCode);
		FPlatformProcess::CloseProc(Proc);
		FPlatformProcess::ClosePipe(ReadPipe, WritePipe);

		if (bTimedOut)
		{
			OutError = FString::Printf(TEXT("ffmpeg encoding timed out after %.0fs."), TimeoutSeconds);
			return false;
		}
		if (ReturnCode != 0 || !FPaths::FileExists(OutputMp4))
		{
			const FString Tail = CombinedOutput.Len() > 400 ? CombinedOutput.Right(400) : CombinedOutput;
			OutError = FString::Printf(TEXT("ffmpeg exited with code %d: %s"), ReturnCode, *Tail);
			return false;
		}
		return true;
	}

	static bool BuildContactSheetJpeg(
		const FString& FramesDir,
		const FString& OutputJpg,
		int32 Columns,
		int32 MaxTiles,
		FString& OutError)
	{
		TArray<FString> FrameFiles;
		IFileManager::Get().FindFiles(FrameFiles, *(FramesDir / TEXT("*.png")), true, false);
		FrameFiles.Sort();
		if (FrameFiles.Num() == 0)
		{
			OutError = TEXT("No PNG frames found for contact sheet.");
			return false;
		}

		const int32 TileCap = FMath::Clamp(MaxTiles, 1, 36);
		const int32 TargetCount = FMath::Min(FrameFiles.Num(), TileCap);
		TArray<int32> Indices;
		Indices.Reserve(TargetCount);
		if (TargetCount == 1)
		{
			Indices.Add(0);
		}
		else
		{
			for (int32 i = 0; i < TargetCount; ++i)
			{
				const int32 Idx = FMath::RoundToInt(static_cast<double>(i) * static_cast<double>(FrameFiles.Num() - 1) / static_cast<double>(TargetCount - 1));
				Indices.Add(FMath::Clamp(Idx, 0, FrameFiles.Num() - 1));
			}
		}

		IImageWrapperModule& ImageWrapperModule = FModuleManager::LoadModuleChecked<IImageWrapperModule>(TEXT("ImageWrapper"));

		const int32 Cols = FMath::Min(FMath::Clamp(Columns, 1, 8), Indices.Num());
		const int32 Rows = (Indices.Num() + Cols - 1) / Cols;
		constexpr int32 Pad = 4;
		constexpr int32 MaxSheetWidth = 1280;

		int32 TileW = 0;
		int32 TileH = 0;
		int32 SheetW = 0;
		int32 SheetH = 0;
		TArray<FColor> SheetPixels;

		for (int32 TileIdx = 0; TileIdx < Indices.Num(); ++TileIdx)
		{
			const FString FramePath = FramesDir / FrameFiles[Indices[TileIdx]];
			TArray<uint8> PngData;
			if (!FFileHelper::LoadFileToArray(PngData, *FramePath))
			{
				continue;
			}
			FImage Decoded;
			if (!ImageWrapperModule.DecompressImage(PngData.GetData(), PngData.Num(), Decoded))
			{
				continue;
			}
			Decoded.ChangeFormat(ERawImageFormat::BGRA8, EGammaSpace::sRGB);

			const int32 SrcW = Decoded.SizeX;
			const int32 SrcH = Decoded.SizeY;
			if (SrcW <= 0 || SrcH <= 0)
			{
				continue;
			}

			if (SheetPixels.Num() == 0)
			{
				TileW = FMath::Max(80, FMath::Min(SrcW, (MaxSheetWidth - (Cols + 1) * Pad) / Cols));
				TileH = FMath::Max(45, FMath::RoundToInt(static_cast<float>(SrcH) * (static_cast<float>(TileW) / static_cast<float>(SrcW))));
				SheetW = Cols * TileW + (Cols + 1) * Pad;
				SheetH = Rows * TileH + (Rows + 1) * Pad;
				SheetPixels.Init(FColor(18, 18, 22, 255), SheetW * SheetH);
			}

			TArray<FColor> SrcColors;
			SrcColors.SetNumUninitialized(SrcW * SrcH);
			FMemory::Memcpy(SrcColors.GetData(), Decoded.RawData.GetData(), SrcW * SrcH * sizeof(FColor));

			TArray<FColor> TileColors;
			BilinearDownscaleBGRA8(SrcColors, SrcW, SrcH, TileColors, TileW, TileH);

			const int32 R = TileIdx / Cols;
			const int32 C = TileIdx % Cols;
			const int32 X0 = Pad + C * (TileW + Pad);
			const int32 Y0 = Pad + R * (TileH + Pad);
			for (int32 y = 0; y < TileH; ++y)
			{
				const int32 DstRow = (Y0 + y) * SheetW + X0;
				const int32 SrcRow = y * TileW;
				FMemory::Memcpy(SheetPixels.GetData() + DstRow, TileColors.GetData() + SrcRow, TileW * sizeof(FColor));
			}
		}

		if (SheetPixels.Num() == 0 || SheetW <= 0 || SheetH <= 0)
		{
			OutError = TEXT("Failed to decode frames while building contact sheet.");
			return false;
		}

		FImageView SheetView(SheetPixels.GetData(), SheetW, SheetH, ERawImageFormat::BGRA8);
		TArray64<uint8> JpegData;
		if (!ImageWrapperModule.CompressImage(JpegData, EImageFormat::JPEG, SheetView, 85))
		{
			OutError = TEXT("Failed to compress contact sheet JPEG.");
			return false;
		}

		if (!FFileHelper::SaveArrayToFile(MakeArrayView(JpegData.GetData(), JpegData.Num()), *OutputJpg))
		{
			OutError = FString::Printf(TEXT("Failed to save contact sheet to '%s'."), *OutputJpg);
			return false;
		}
		return true;
	}
}

class FAgentFrameworkSubmixRecorder final : public ISubmixBufferListener
{
public:
	static constexpr int32 MaxBufferedSamples = 60 * 48000 * 2; // 60s stereo @ 48 kHz cap

	virtual void OnNewSubmixBuffer(
		const USoundSubmix* /*OwningSubmix*/,
		float* AudioData,
		int32 NumSamples,
		int32 InNumChannels,
		const int32 InSampleRate,
		double /*AudioClock*/) override
	{
		if (!AudioData || NumSamples <= 0 || InNumChannels <= 0 || InSampleRate <= 0)
		{
			return;
		}

		FScopeLock Lock(&BufferCS);
		if (SampleRate == 0)
		{
			SampleRate = InSampleRate;
			NumChannels = InNumChannels;
		}
		if (Samples.Num() >= MaxBufferedSamples)
		{
			return;
		}

		const int32 ToCopy = FMath::Min(NumSamples, MaxBufferedSamples - Samples.Num());
		const int32 StartIdx = Samples.AddUninitialized(ToCopy);
		for (int32 i = 0; i < ToCopy; ++i)
		{
			const float Clamped = FMath::Clamp(AudioData[i], -1.0f, 1.0f);
			Samples[StartIdx + i] = static_cast<int16>(Clamped * 32767.0f);
		}
	}

	virtual bool IsRenderingAudio() const override
	{
		return true;
	}

	virtual const FString& GetListenerName() const override
	{
		static const FString Name = TEXT("AgentFrameworkVideoCaptureSubmixRecorder");
		return Name;
	}

	bool WriteWav(const FString& OutputPath, FString& OutError)
	{
		TArray<int16> Copy;
		int32 LocalChannels = 0;
		int32 LocalSampleRate = 0;
		{
			FScopeLock Lock(&BufferCS);
			Copy = Samples;
			LocalChannels = NumChannels;
			LocalSampleRate = SampleRate;
		}
		return AgentFrameworkVideoCaptureInternal::WritePcm16WavFile(OutputPath, Copy, LocalChannels, LocalSampleRate, OutError);
	}

private:
	FCriticalSection BufferCS;
	TArray<int16> Samples;
	int32 NumChannels = 0;
	int32 SampleRate = 0;
};

FAgentFrameworkVideoCaptureSession& FAgentFrameworkVideoCaptureSession::Get()
{
	static FAgentFrameworkVideoCaptureSession Instance;
	return Instance;
}

FAgentFrameworkVideoCaptureSession::~FAgentFrameworkVideoCaptureSession()
{
	Shutdown();
}

bool FAgentFrameworkVideoCaptureSession::IsSafeOutputSlug(const FString& Slug)
{
	if (Slug.IsEmpty())
	{
		return true;
	}
	if (Slug.Len() > 64 || Slug.Contains(TEXT("..")))
	{
		return false;
	}
	for (TCHAR Ch : Slug)
	{
		if (!FChar::IsAlnum(Ch) && Ch != TEXT('_') && Ch != TEXT('-'))
		{
			return false;
		}
	}
	return true;
}

FIntPoint FAgentFrameworkVideoCaptureSession::ComputeEvenScaledSize(int32 SrcWidth, int32 SrcHeight, int32 TargetMaxWidth)
{
	using namespace AgentFrameworkVideoCaptureInternal;
	if (SrcWidth <= 0 || SrcHeight <= 0)
	{
		return FIntPoint(MakeEvenDim(TargetMaxWidth), MakeEvenDim(TargetMaxWidth * 9 / 16));
	}
	if (SrcWidth > TargetMaxWidth)
	{
		const float Scale = static_cast<float>(TargetMaxWidth) / static_cast<float>(SrcWidth);
		const int32 ScaledH = FMath::Max(2, FMath::FloorToInt(static_cast<float>(SrcHeight) * Scale));
		return FIntPoint(MakeEvenDim(TargetMaxWidth), MakeEvenDim(ScaledH));
	}
	return FIntPoint(MakeEvenDim(SrcWidth), MakeEvenDim(SrcHeight));
}

void FAgentFrameworkVideoCaptureSession::PruneOldCaptures(const FString& CapturesRootDir) const
{
	IFileManager& FM = IFileManager::Get();
	if (!FM.DirectoryExists(*CapturesRootDir))
	{
		return;
	}

	TArray<FString> SubDirs;
	FM.FindFiles(SubDirs, *(CapturesRootDir / TEXT("*")), /*Files=*/false, /*Directories=*/true);
	if (SubDirs.Num() < MaxRetainedSessions)
	{
		return;
	}

	struct FDirEntry
	{
		FString Path;
		FDateTime Timestamp;
	};
	TArray<FDirEntry> Entries;
	Entries.Reserve(SubDirs.Num());
	for (const FString& Name : SubDirs)
	{
		const FString FullPath = CapturesRootDir / Name;
		Entries.Add({ FullPath, FM.GetTimeStamp(*FullPath) });
	}
	Entries.Sort([](const FDirEntry& A, const FDirEntry& B)
	{
		return A.Timestamp > B.Timestamp;
	});

	const int32 KeepExisting = FMath::Max(0, MaxRetainedSessions - 1);
	for (int32 i = KeepExisting; i < Entries.Num(); ++i)
	{
		FM.DeleteDirectory(*Entries[i].Path, /*RequireExists=*/false, /*Tree=*/true);
	}
}

bool FAgentFrameworkVideoCaptureSession::StartCapture(
	const FAgentFrameworkVideoCaptureStartOptions& Options,
	FAgentFrameworkVideoCaptureStartResult& OutResult,
	FString& OutError)
{
	if (bIsCapturing)
	{
		OutError = FString::Printf(TEXT("A video capture session ('%s') is already active. Call StopVideoCapture first."), *SessionId);
		return false;
	}

	if (!GEditor)
	{
		OutError = TEXT("Unreal Editor instance is not available.");
		return false;
	}

	const FString TrimmedSlug = Options.OutputName.TrimStartAndEnd();
	if (!IsSafeOutputSlug(TrimmedSlug))
	{
		OutError = FString::Printf(TEXT("Invalid OutputName '%s'. Use 1-64 characters matching [A-Za-z0-9_-] with no traversal or slashes."), *Options.OutputName);
		return false;
	}

	const FString RequestedTarget = Options.CaptureTarget.TrimStartAndEnd();
	const bool bTargetAuto = RequestedTarget.IsEmpty() || RequestedTarget.Equals(TEXT("Auto"), ESearchCase::IgnoreCase);
	const bool bTargetPIE = RequestedTarget.Equals(TEXT("PIE"), ESearchCase::IgnoreCase);
	const bool bTargetEditor = RequestedTarget.Equals(TEXT("EditorViewport"), ESearchCase::IgnoreCase);
	if (!bTargetAuto && !bTargetPIE && !bTargetEditor)
	{
		OutError = FString::Printf(TEXT("Invalid CaptureTarget '%s'. Expected Auto, PIE, or EditorViewport."), *Options.CaptureTarget);
		return false;
	}

	const bool bHasPIE = GEditor->PlayWorld != nullptr && GEditor->PlayWorld->GetGameViewport() != nullptr;
	if (bTargetPIE && !bHasPIE)
	{
		OutError = TEXT("CaptureTarget is 'PIE', but no active Play-In-Editor viewport is running.");
		return false;
	}

	bCapturingPIE = bTargetPIE || (bTargetAuto && bHasPIE);
	CaptureTarget = bCapturingPIE ? TEXT("PIE") : TEXT("EditorViewport");

	FIntPoint SrcSize(0, 0);
	if (bCapturingPIE)
	{
		UGameViewportClient* GVC = GEditor->PlayWorld->GetGameViewport();
		if (!GVC || !GVC->Viewport)
		{
			OutError = TEXT("PIE GameViewport is unavailable.");
			return false;
		}
		SrcSize = GVC->Viewport->GetSizeXY();
	}
	else
	{
		FLevelEditorViewportClient* VC = AgentFrameworkVideoCaptureInternal::PickPerspectiveEditorViewport();
		if (!VC || !VC->Viewport)
		{
			OutError = TEXT("No active perspective Editor viewport is available to capture.");
			return false;
		}
		SrcSize = VC->Viewport->GetSizeXY();
	}

	TargetFps = FMath::Clamp(Options.Fps, MinFps, MaxFps);
	TargetMaxWidth = FMath::Clamp(Options.MaxWidth, MinWidth, MaxWidthLimit);
	MaxDurationSeconds = FMath::Clamp(Options.MaxDurationSeconds, MinDurationSeconds, MaxDurationSecondsLimit);
	bIncludeUI = Options.bIncludeUI;
	bIncludeAudio = Options.bIncludeAudio;
	bStopOnPIEEnd = Options.bStopOnPIEEnd;
	bWarnedUnfocusedPIE = false;

	const FIntPoint EvenSize = ComputeEvenScaledSize(SrcSize.X, SrcSize.Y, TargetMaxWidth);
	TargetWidth = EvenSize.X;
	TargetHeight = EvenSize.Y;

	const FString CapturesRoot = FPaths::ConvertRelativePathToFull(FPaths::ProjectSavedDir() / TEXT("AgentCaptures"));
	PruneOldCaptures(CapturesRoot);

	const FString Timestamp = FDateTime::UtcNow().ToString(TEXT("%Y%m%d_%H%M%S"));
	const FString ShortGuid = FGuid::NewGuid().ToString(EGuidFormats::Digits).Left(6);
	SessionId = TrimmedSlug.IsEmpty()
		? FString::Printf(TEXT("%s_%s"), *Timestamp, *ShortGuid)
		: FString::Printf(TEXT("%s_%s_%s"), *Timestamp, *TrimmedSlug, *ShortGuid);

	OutputDirectory = FPaths::Combine(CapturesRoot, SessionId);
	FPaths::NormalizeDirectoryName(OutputDirectory);
	FramesDirectory = FPaths::Combine(OutputDirectory, TEXT("frames"));
	FramePattern = FPaths::Combine(FramesDirectory, TEXT("frame_%06d.png"));
	AudioPath.Reset();

	if (!IFileManager::Get().MakeDirectory(*FramesDirectory, /*Tree=*/true))
	{
		OutError = FString::Printf(TEXT("Failed to create capture directory '%s'."), *FramesDirectory);
		return false;
	}

	CapturedFrames = 0;
	DroppedFrames = 0;
	Warnings.Reset();
	InFlightWrites.Store(0);
	FailedWrites.Store(0);

	// Optional audio submix capture.
	if (bIncludeAudio)
	{
		if (!FApp::CanEverRender())
		{
			Warnings.Add(TEXT("Audio capture skipped: running without rendering/audio context."));
		}
		else
		{
			UWorld* TargetWorld = bCapturingPIE ? GEditor->PlayWorld.Get() : GEditor->GetEditorWorldContext().World();
			FAudioDeviceHandle AudioHandle = TargetWorld ? TargetWorld->GetAudioDevice() : FAudioDeviceHandle();
			if (AudioHandle.IsValid())
			{
				USoundSubmix& MainSubmix = AudioHandle->GetMainSubmixObject();
				AudioRecorder = MakeShared<FAgentFrameworkSubmixRecorder, ESPMode::ThreadSafe>();
				AudioDeviceId = AudioHandle.GetDeviceID();
				AudioHandle->RegisterSubmixBufferListener(AudioRecorder.ToSharedRef(), MainSubmix);
				AudioPath = FPaths::Combine(OutputDirectory, TEXT("audio.wav"));
			}
			else
			{
				Warnings.Add(TEXT("Audio capture skipped: no active FAudioDevice (e.g., -nosound or -nullrhi)."));
			}
		}
	}

	StartTimeSeconds = FPlatformTime::Seconds();
	NextCaptureTimeSeconds = StartTimeSeconds;
	bIsCapturing = true;

	PrePIEEndedHandle = FEditorDelegates::PrePIEEnded.AddRaw(this, &FAgentFrameworkVideoCaptureSession::OnPrePIEEnded);
	TickerHandle = FTSTicker::GetCoreTicker().AddTicker(FTickerDelegate::CreateRaw(this, &FAgentFrameworkVideoCaptureSession::OnTick), 0.0f);

	OutResult.SessionId = SessionId;
	OutResult.OutputDirectory = OutputDirectory;
	OutResult.CaptureTarget = CaptureTarget;
	OutResult.Width = TargetWidth;
	OutResult.Height = TargetHeight;
	OutResult.Fps = TargetFps;
	OutResult.MaxDurationSeconds = MaxDurationSeconds;
	OutResult.bIncludeUI = bIncludeUI;
	OutResult.bIncludeAudio = AudioRecorder.IsValid();

	UE_LOG(LogAgentFramework, Log, TEXT("VideoCapture: Started session '%s' (%s, %dx%d @ %d FPS, max %.1fs, UI=%d, Audio=%d)."),
		*SessionId, *CaptureTarget, TargetWidth, TargetHeight, TargetFps, MaxDurationSeconds, bIncludeUI ? 1 : 0, AudioRecorder.IsValid() ? 1 : 0);
	return true;
}

bool FAgentFrameworkVideoCaptureSession::OnTick(float /*DeltaTime*/)
{
	if (!bIsCapturing || IsEngineExitRequested() || GExitPurge)
	{
		return false;
	}

	const double Now = FPlatformTime::Seconds();
	const double Elapsed = Now - StartTimeSeconds;
	if (Elapsed >= static_cast<double>(MaxDurationSeconds) || CapturedFrames >= MaxFramesPerSession)
	{
		// Stop ticking; keep captured frames ready until StopVideoCapture (or CaptureViewportClip auto-stop) runs.
		TickerHandle.Reset();
		return false;
	}

	if (Now < NextCaptureTimeSeconds)
	{
		return true;
	}

	CaptureSingleFrame();

	const double Interval = 1.0 / static_cast<double>(TargetFps);
	NextCaptureTimeSeconds += Interval;
	// Avoid burst catch-up after a shader compilation hitch.
	if (NextCaptureTimeSeconds < Now - Interval)
	{
		NextCaptureTimeSeconds = Now + Interval;
	}

	return true;
}

bool FAgentFrameworkVideoCaptureSession::CaptureSingleFrame()
{
	if (!GEditor)
	{
		return false;
	}

	if (InFlightWrites.Load() >= MaxInFlightWrites)
	{
		++DroppedFrames;
		return false;
	}

	TArray<FColor> RawPixels;
	FIntVector RawSize(0, 0, 0);
	bool bCaptured = false;

	if (bCapturingPIE)
	{
		if (!GEditor->PlayWorld)
		{
			return false;
		}
		UGameViewportClient* GVC = GEditor->PlayWorld->GetGameViewport();
		if (!GVC || !GVC->Viewport)
		{
			return false;
		}

		if (!bWarnedUnfocusedPIE && !GVC->Viewport->HasFocus())
		{
			bWarnedUnfocusedPIE = true;
			Warnings.Add(TEXT("PIE viewport lacked focus during capture; unfocused PIE worlds may throttle or pause actors."));
		}

		if (bIncludeUI && FSlateApplication::IsInitialized())
		{
			TSharedPtr<SWidget> Widget = GVC->GetGameViewportWidget();
			if (!Widget.IsValid())
			{
				Widget = GVC->GetWindow();
			}
			if (Widget.IsValid())
			{
				bCaptured = FSlateApplication::Get().TakeScreenshot(Widget.ToSharedRef(), RawPixels, RawSize);
			}
		}
		if (!bCaptured)
		{
			bCaptured = GVC->Viewport->ReadPixels(RawPixels);
			if (bCaptured)
			{
				const FIntPoint VPSize = GVC->Viewport->GetSizeXY();
				RawSize = FIntVector(VPSize.X, VPSize.Y, 0);
			}
		}
	}
	else
	{
		FLevelEditorViewportClient* VC = AgentFrameworkVideoCaptureInternal::PickPerspectiveEditorViewport();
		if (!VC || !VC->Viewport)
		{
			return false;
		}
		if (bIncludeUI && FSlateApplication::IsInitialized())
		{
			TSharedPtr<SEditorViewport> EditorWidget = VC->GetEditorViewportWidget();
			if (EditorWidget.IsValid())
			{
				bCaptured = FSlateApplication::Get().TakeScreenshot(EditorWidget.ToSharedRef(), RawPixels, RawSize);
			}
		}
		if (!bCaptured)
		{
			bCaptured = VC->Viewport->ReadPixels(RawPixels);
			if (bCaptured)
			{
				const FIntPoint VPSize = VC->Viewport->GetSizeXY();
				RawSize = FIntVector(VPSize.X, VPSize.Y, 0);
			}
		}
	}

	if (!bCaptured || RawSize.X <= 0 || RawSize.Y <= 0 || RawPixels.Num() < RawSize.X * RawSize.Y)
	{
		++DroppedFrames;
		return false;
	}

	const int32 FrameIndex = CapturedFrames++;
	const int32 OutW = TargetWidth;
	const int32 OutH = TargetHeight;
	const FString OutputFile = FPaths::Combine(FramesDirectory, FString::Printf(TEXT("frame_%06d.png"), FrameIndex));
	InFlightWrites.IncrementExchange();

	Async(EAsyncExecution::ThreadPool, [this, Pixels = MoveTemp(RawPixels), SrcW = RawSize.X, SrcH = RawSize.Y, OutW, OutH, OutputFile]() mutable
	{
		TArray<FColor> Scaled;
		AgentFrameworkVideoCaptureInternal::BilinearDownscaleBGRA8(Pixels, SrcW, SrcH, Scaled, OutW, OutH);

		bool bSaved = false;
		if (IImageWrapperModule* ImgMod = FModuleManager::GetModulePtr<IImageWrapperModule>(TEXT("ImageWrapper")))
		{
			FImageView View(Scaled.GetData(), OutW, OutH, ERawImageFormat::BGRA8);
			TArray64<uint8> PngBytes;
			if (ImgMod->CompressImage(PngBytes, EImageFormat::PNG, View))
			{
				bSaved = FFileHelper::SaveArrayToFile(MakeArrayView(PngBytes.GetData(), PngBytes.Num()), *OutputFile);
			}
		}
		if (!bSaved)
		{
			FailedWrites.IncrementExchange();
		}
		InFlightWrites.DecrementExchange();
	});

	return true;
}

void FAgentFrameworkVideoCaptureSession::OnPrePIEEnded(const bool /*bIsSimulating*/)
{
	if (bIsCapturing && bCapturingPIE && bStopOnPIEEnd)
	{
		if (TickerHandle.IsValid())
		{
			FTSTicker::GetCoreTicker().RemoveTicker(TickerHandle);
			TickerHandle.Reset();
		}
		DetachAudioRecorder();
		Warnings.Add(TEXT("PIE ended while video capture was active; recording stopped automatically."));
	}
}

void FAgentFrameworkVideoCaptureSession::DetachAudioRecorder()
{
	if (!AudioRecorder.IsValid())
	{
		return;
	}

	if (GEngine && AudioDeviceId != INDEX_NONE)
	{
		FAudioDeviceHandle Handle = GEngine->GetAudioDeviceManager()
			? GEngine->GetAudioDeviceManager()->GetAudioDevice(AudioDeviceId)
			: FAudioDeviceHandle();
		if (Handle.IsValid())
		{
			Handle->UnregisterSubmixBufferListener(AudioRecorder.ToSharedRef(), Handle->GetMainSubmixObject());
		}
	}
	AudioDeviceId = INDEX_NONE;
}

void FAgentFrameworkVideoCaptureSession::WaitForInFlightWrites(double TimeoutSeconds)
{
	const double Deadline = FPlatformTime::Seconds() + TimeoutSeconds;
	while (InFlightWrites.Load() > 0 && FPlatformTime::Seconds() < Deadline)
	{
		FPlatformProcess::Sleep(0.01f);
	}
}

bool FAgentFrameworkVideoCaptureSession::StopCapture(
	const FAgentFrameworkVideoCaptureStopOptions& Options,
	FAgentFrameworkVideoCaptureStopResult& OutResult,
	FString& OutError)
{
	if (!bIsCapturing)
	{
		OutError = TEXT("No active video capture session to stop.");
		return false;
	}

	if (TickerHandle.IsValid())
	{
		FTSTicker::GetCoreTicker().RemoveTicker(TickerHandle);
		TickerHandle.Reset();
	}
	if (PrePIEEndedHandle.IsValid())
	{
		FEditorDelegates::PrePIEEnded.Remove(PrePIEEndedHandle);
		PrePIEEndedHandle.Reset();
	}

	const double Elapsed = FMath::Max(0.001, FPlatformTime::Seconds() - StartTimeSeconds);
	bIsCapturing = false;

	DetachAudioRecorder();
	WaitForInFlightWrites(15.0);

	const int32 FinalFailedWrites = FailedWrites.Load();
	if (FinalFailedWrites > 0)
	{
		Warnings.Add(FString::Printf(TEXT("%d frame(s) failed to compress or write."), FinalFailedWrites));
	}
	if (DroppedFrames > 0)
	{
		Warnings.Add(FString::Printf(TEXT("Dropped %d frame(s) due to capture back-pressure."), DroppedFrames));
	}

	OutResult.SessionId = SessionId;
	OutResult.FramePattern = FramePattern;
	OutResult.Width = TargetWidth;
	OutResult.Height = TargetHeight;
	OutResult.DurationSeconds = static_cast<float>(Elapsed);
	OutResult.FrameCount = FMath::Max(0, CapturedFrames - FinalFailedWrites);
	OutResult.ActualFps = OutResult.FrameCount > 0 ? static_cast<float>(static_cast<double>(OutResult.FrameCount) / Elapsed) : 0.0f;
	OutResult.EncoderUsed = TEXT("none_frames_only");

	if (OutResult.FrameCount > 0 && OutResult.ActualFps < static_cast<float>(TargetFps) * 0.5f)
	{
		Warnings.Add(FString::Printf(TEXT("Actual FPS (%.1f) was below half of target (%d FPS)."), OutResult.ActualFps, TargetFps));
	}

	// Flush audio WAV if active.
	if (AudioRecorder.IsValid() && !AudioPath.IsEmpty())
	{
		FString AudioErr;
		if (AudioRecorder->WriteWav(AudioPath, AudioErr))
		{
			OutResult.AudioPath = AudioPath;
		}
		else
		{
			Warnings.Add(AudioErr);
		}
		AudioRecorder.Reset();
	}

	// Build contact sheet JPEG before optional frame cleanup.
	if (Options.bGenerateContactSheet && OutResult.FrameCount > 0)
	{
		const FString SheetPath = FPaths::Combine(OutputDirectory, TEXT("contact_sheet.jpg"));
		FString SheetErr;
		if (AgentFrameworkVideoCaptureInternal::BuildContactSheetJpeg(
			FramesDirectory,
			SheetPath,
			Options.ContactSheetColumns,
			Options.ContactSheetMaxTiles,
			SheetErr))
		{
			OutResult.ContactSheetPath = SheetPath;
		}
		else
		{
			Warnings.Add(SheetErr);
		}
	}

	// Optional ffmpeg MP4 encode.
	if (Options.bEncodeMp4 && OutResult.FrameCount > 0)
	{
		const FString FfmpegExe = AgentFrameworkVideoCaptureInternal::FindFfmpegExecutable();
		if (!FfmpegExe.IsEmpty())
		{
			const FString Mp4Path = FPaths::Combine(OutputDirectory, TEXT("clip.mp4"));
			FString EncErr;
			const float EncodeFps = FMath::Max(1.0f, OutResult.ActualFps > 0.5f ? OutResult.ActualFps : static_cast<float>(TargetFps));
			if (AgentFrameworkVideoCaptureInternal::RunFfmpegEncode(FfmpegExe, FramePattern, OutResult.AudioPath, EncodeFps, Mp4Path, 60.0, EncErr))
			{
				OutResult.VideoPath = Mp4Path;
				OutResult.EncoderUsed = TEXT("ffmpeg");
				if (!Options.bKeepFrames)
				{
					IFileManager::Get().DeleteDirectory(*FramesDirectory, /*RequireExists=*/false, /*Tree=*/true);
				}
			}
			else
			{
				Warnings.Add(EncErr);
			}
		}
		else
		{
			Warnings.Add(TEXT("ffmpeg not found on PATH or AGENTFRAMEWORK_FFMPEG_PATH; preserved PNG frames for bridge MediaJobStart encoding."));
		}
	}

	OutResult.Warning = FString::Join(Warnings, TEXT("; "));
	Warnings.Reset();
	return true;
}

FAgentFrameworkVideoCaptureStatusResult FAgentFrameworkVideoCaptureSession::GetStatus() const
{
	FAgentFrameworkVideoCaptureStatusResult Status;
	Status.bIsCapturing = bIsCapturing;
	if (bIsCapturing)
	{
		const float Elapsed = static_cast<float>(FMath::Max(0.0, FPlatformTime::Seconds() - StartTimeSeconds));
		Status.SessionId = SessionId;
		Status.CaptureTarget = CaptureTarget;
		Status.OutputDirectory = OutputDirectory;
		Status.CapturedFrames = CapturedFrames;
		Status.DroppedFrames = DroppedFrames;
		Status.ElapsedSeconds = Elapsed;
		Status.RemainingSeconds = FMath::Max(0.0f, MaxDurationSeconds - Elapsed);
	}
	return Status;
}

void FAgentFrameworkVideoCaptureSession::Shutdown()
{
	if (TickerHandle.IsValid())
	{
		FTSTicker::GetCoreTicker().RemoveTicker(TickerHandle);
		TickerHandle.Reset();
	}
	if (PrePIEEndedHandle.IsValid())
	{
		FEditorDelegates::PrePIEEnded.Remove(PrePIEEndedHandle);
		PrePIEEndedHandle.Reset();
	}
	DetachAudioRecorder();
	AudioRecorder.Reset();
	WaitForInFlightWrites(5.0);
	bIsCapturing = false;
	Warnings.Reset();
}
