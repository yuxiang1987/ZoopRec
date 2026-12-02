#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <dwmapi.h>
#include <d3d11.h>
#include <audioclient.h>
#include <mmdeviceapi.h>
#include <functiondiscoverykeys_devpkey.h>
#include <propvarutil.h>
#include <windows.graphics.capture.interop.h>
#include <windows.graphics.directx.direct3d11.interop.h>

#include <winrt/Windows.Foundation.h>
#include <winrt/Windows.Graphics.Capture.h>
#include <winrt/Windows.Graphics.DirectX.Direct3D11.h>

#include <atomic>
#include <cstdint>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <memory>
#include <optional>
#include <stdexcept>
#include <vector>

using namespace winrt;
using namespace winrt::Windows::Graphics;
using namespace winrt::Windows::Graphics::Capture;
using namespace winrt::Windows::Graphics::DirectX;
using namespace winrt::Windows::Graphics::DirectX::Direct3D11;
namespace fs = std::filesystem;

int64_t Clock100ns() {
    LARGE_INTEGER ticks{}, frequency{};
    QueryPerformanceCounter(&ticks);
    QueryPerformanceFrequency(&frequency);
    return ticks.QuadPart / frequency.QuadPart * 10'000'000
        + ticks.QuadPart % frequency.QuadPart * 10'000'000 / frequency.QuadPart;
}

std::ofstream Output(const fs::path& path) {
    std::ofstream file;
    file.exceptions(std::ios::failbit | std::ios::badbit);
    file.open(path, std::ios::binary);
    return file;
}

struct Geometry {
    RECT rect{};
    UINT dpi{};
    bool operator==(const Geometry& rhs) const {
        return EqualRect(&rect, &rhs.rect) && dpi == rhs.dpi;
    }
};

std::optional<Geometry> WindowGeometry(HWND window) {
    Geometry result{};
    if (FAILED(DwmGetWindowAttribute(window, DWMWA_EXTENDED_FRAME_BOUNDS,
            &result.rect, sizeof(result.rect)))) {
        return {};
    }
    result.dpi = GetDpiForWindow(window);
    return result;
}

struct Click {
    int64_t clock;
    POINT point;
    Geometry geometry;
};

struct ClickCapture {
    HWND target;
    std::vector<Click> clicks;
    bool allocationFailed{};
};

ClickCapture* activeClicks{};

LRESULT CALLBACK Mouse(int code, WPARAM message, LPARAM data) {
    if (code == HC_ACTION && message == WM_LBUTTONDOWN && activeClicks) {
        const auto& mouse = *reinterpret_cast<const MSLLHOOKSTRUCT*>(data);
        const auto target = activeClicks->target;
        const auto clock = Clock100ns()
            - static_cast<int64_t>(GetTickCount() - mouse.time) * 10'000;
        if (!(mouse.flags & LLMHF_INJECTED)
            && GetAncestor(WindowFromPoint(mouse.pt), GA_ROOT) == target) {
            if (auto geometry = WindowGeometry(target); geometry && PtInRect(&geometry->rect, mouse.pt)) {
                try {
                    activeClicks->clicks.push_back({clock, mouse.pt, *geometry});
                } catch (...) {
                    activeClicks->allocationFailed = true;
                }
            }
        }
    }
    return CallNextHookEx(nullptr, code, message, data);
}

struct MouseHook {
    HHOOK handle{};
    ~MouseHook() {
        activeClicks = nullptr;
        if (handle) UnhookWindowsHookEx(handle);
    }
};

struct Audio {
    com_ptr<IAudioClient> client;
    com_ptr<IAudioCaptureClient> capture;
    UINT16 blockAlign{};
    std::vector<char> silence;
    uint64_t offset{};

    Audio(const fs::path& output) {
        auto enumerator = create_instance<IMMDeviceEnumerator>(__uuidof(MMDeviceEnumerator));
        com_ptr<IMMDevice> endpoint;
        check_hresult(enumerator->GetDefaultAudioEndpoint(eCapture, eConsole, endpoint.put()));
        wchar_t* rawId{};
        check_hresult(endpoint->GetId(&rawId));
        std::unique_ptr<wchar_t, decltype(&CoTaskMemFree)> id(rawId, CoTaskMemFree);
        com_ptr<IPropertyStore> properties;
        check_hresult(endpoint->OpenPropertyStore(STGM_READ, properties.put()));
        PROPVARIANT name{};
        check_hresult(properties->GetValue(PKEY_Device_FriendlyName, &name));
        const std::wstring friendlyName = name.vt == VT_LPWSTR ? name.pwszVal : L"";
        PropVariantClear(&name);
        check_hresult(endpoint->Activate(__uuidof(IAudioClient), CLSCTX_ALL, nullptr, client.put_void()));
        WAVEFORMATEX* rawFormat{};
        check_hresult(client->GetMixFormat(&rawFormat));
        std::unique_ptr<WAVEFORMATEX, decltype(&CoTaskMemFree)> format(rawFormat, CoTaskMemFree);
        blockAlign = format->nBlockAlign;
        auto info = Output(output / "audio-endpoint.txt");
        info << to_string(friendlyName) << '\n' << to_string(id.get()) << '\n'
             << format->nSamplesPerSec << " Hz, " << format->nChannels << " channels, "
             << format->wBitsPerSample << " bits, block alignment " << blockAlign << '\n';
        auto fmt = Output(output / "audio-format.bin");
        fmt.write(reinterpret_cast<const char*>(format.get()), sizeof(WAVEFORMATEX) + format->cbSize);
        check_hresult(client->Initialize(AUDCLNT_SHAREMODE_SHARED, 0, 2'000'000, 0, format.get(), nullptr));
        check_hresult(client->GetService(__uuidof(IAudioCaptureClient), capture.put_void()));
    }

    void Drain(std::ofstream& pcm, std::ofstream& packets, int64_t start) {
        UINT32 pending{};
        while (true) {
            check_hresult(capture->GetNextPacketSize(&pending));
            if (!pending) break;
            BYTE* bytes{};
            UINT32 frames{};
            DWORD flags{};
            UINT64 devicePosition{}, clock{};
            check_hresult(capture->GetBuffer(&bytes, &frames, &flags, &devicePosition, &clock));
            if (!frames) break;
            const auto size = static_cast<size_t>(frames) * blockAlign;
            const auto data = reinterpret_cast<const char*>(bytes);
            if (flags & AUDCLNT_BUFFERFLAGS_SILENT) silence.resize(size, 0);
            pcm.write(flags & AUDCLNT_BUFFERFLAGS_SILENT ? silence.data() : data, size);
            check_hresult(capture->ReleaseBuffer(frames));
            packets << offset << ',' << frames << ',' << devicePosition << ',' << clock << ',';
            if (!(flags & AUDCLNT_BUFFERFLAGS_TIMESTAMP_ERROR)) {
                packets << (static_cast<int64_t>(clock) - start) / 10;
            }
            packets << ',' << flags << '\n';
            offset += size;
        }
    }
};

void Record(HWND target, const fs::path& output, int seconds) {
    if (!IsWindowVisible(target) || IsIconic(target) || GetAncestor(target, GA_ROOT) != target) {
        throw std::runtime_error("Select a visible, non-minimized top-level window.");
    }
    if (!GraphicsCaptureSession::IsSupported()) throw std::runtime_error("WGC is unavailable.");
    if (!fs::create_directory(output)) throw std::runtime_error("Use a fresh output directory.");

    auto interop = get_activation_factory<GraphicsCaptureItem, IGraphicsCaptureItemInterop>();
    GraphicsCaptureItem item{nullptr};
    check_hresult(interop->CreateForWindow(target, guid_of<GraphicsCaptureItem>(), put_abi(item)));
    std::atomic_bool closed{};
    auto closedHandler = item.Closed(auto_revoke, [&](auto&&, auto&&) { closed = true; });
    com_ptr<ID3D11Device> gpu;
    com_ptr<ID3D11DeviceContext> context;
    check_hresult(D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr,
        D3D11_CREATE_DEVICE_BGRA_SUPPORT, nullptr, 0, D3D11_SDK_VERSION, gpu.put(), nullptr, context.put()));
    com_ptr<::IInspectable> inspectable;
    check_hresult(CreateDirect3D11DeviceFromDXGIDevice(gpu.as<IDXGIDevice>().get(), inspectable.put()));
    auto device = inspectable.as<IDirect3DDevice>();
    constexpr auto pixelFormat = DirectXPixelFormat::B8G8R8A8UIntNormalized;
    auto poolSize = item.Size();
    auto pool = Direct3D11CaptureFramePool::CreateFreeThreaded(device, pixelFormat, 4, poolSize);
    auto session = pool.CreateCaptureSession(item);
    bool cursorExcluded = false;
    try {
        session.IsCursorCaptureEnabled(false);
        cursorExcluded = !session.IsCursorCaptureEnabled();
    } catch (const hresult_error&) {
        // Preserve the frame as delivered when the cursor setting is unsupported.
    }

    Audio audio(output);
    auto video = Output(output / "video.bgra");
    auto frames = Output(output / "frames.csv");
    auto geometryLog = Output(output / "geometry.csv");
    auto clicks = Output(output / "clicks.csv");
    auto pcm = Output(output / "audio.pcm");
    auto packets = Output(output / "audio-packets.csv");
    auto summary = Output(output / "session.txt");
    frames << "offset_bytes,width,height,pts_us\n";
    geometryLog << "observed_us,left,top,right,bottom,dpi\n";
    clicks << "pts_us,screen_x,screen_y,left,top,right,bottom,dpi,x,y\n" << std::setprecision(12);
    packets << "offset_bytes,frames,device_position,qpc_100ns,pts_us,flags\n";

    ClickCapture collector{target, {}, false};
    MouseHook hook{SetWindowsHookExW(WH_MOUSE_LL, Mouse, GetModuleHandleW(nullptr), 0)};
    check_bool(hook.handle);
    activeClicks = &collector;
    const auto armedDpi = GetDpiForWindow(target);
    std::cout << "Armed. Target DPI: " << armedDpi << " (" << (armedDpi * 100 + 48) / 96
        << "%). Click a blank area in the selected window to start recording.\n" << std::flush;
    const auto deadline = Clock100ns() + 900'000'000;
    MSG message{};
    while (collector.clicks.empty() && Clock100ns() < deadline && !closed) {
        while (PeekMessageW(&message, nullptr, 0, 0, PM_REMOVE)) DispatchMessageW(&message);
        Sleep(2);
    }
    if (collector.clicks.empty()) throw std::runtime_error("No start click in the selected window.");
    collector.clicks.clear();
    const auto start = Clock100ns();
    const auto end = start + static_cast<int64_t>(seconds) * 10'000'000;
    check_hresult(audio.client->Start());
    session.StartCapture();
    std::cout << "Recording for " << seconds << " seconds.\n" << std::flush;

    std::optional<Geometry> lastGeometry;
    com_ptr<ID3D11Texture2D> staging;
    SizeInt32 stagingSize{};
    std::vector<char> pixels;
    uint64_t offset{};
    uint64_t frameCount{}, discardedFrames{}, undersizedSurfaces{};
    while (Clock100ns() < end && !closed) {
        while (PeekMessageW(&message, nullptr, 0, 0, PM_REMOVE)) DispatchMessageW(&message);
        if (auto current = WindowGeometry(target); current && current != lastGeometry) {
            const auto& rect = current->rect;
            geometryLog << (Clock100ns() - start) / 10 << ',' << rect.left << ',' << rect.top
                << ',' << rect.right << ',' << rect.bottom << ',' << current->dpi << '\n';
            if (lastGeometry && lastGeometry->dpi != current->dpi) {
                std::cout << "Target DPI changed: " << lastGeometry->dpi << " -> " << current->dpi
                    << '\n' << std::flush;
            }
            lastGeometry = current;
        }
        audio.Drain(pcm, packets, start);
        auto frame = pool.TryGetNextFrame();
        if (!frame) {
            Sleep(2);
            continue;
        }
        const auto size = frame.ContentSize();
        const auto pts = frame.SystemRelativeTime().count();
        if (size.Width <= 0 || size.Height <= 0) {
            ++discardedFrames;
            continue;
        }
        if (size.Width != poolSize.Width || size.Height != poolSize.Height) {
            frame.Close();
            frame = nullptr;
            poolSize = size;
            pool.Recreate(device, pixelFormat, 4, poolSize);
            ++discardedFrames;
            continue;
        }
        if (pts < start || pts >= end) continue;
        com_ptr<ID3D11Texture2D> source;
        check_hresult(frame.Surface().as<::Windows::Graphics::DirectX::Direct3D11::IDirect3DDxgiInterfaceAccess>()->GetInterface(
            __uuidof(ID3D11Texture2D), source.put_void()));
        D3D11_TEXTURE2D_DESC desc{};
        source->GetDesc(&desc);
        const auto width = static_cast<UINT>(size.Width);
        const auto height = static_cast<UINT>(size.Height);
        if (desc.Width < width || desc.Height < height) {
            // Frames delivered around a resize can still use the earlier pool's texture size.
            ++discardedFrames;
            ++undersizedSurfaces;
            continue;
        }
        if (!staging || size.Width != stagingSize.Width || size.Height != stagingSize.Height) {
            desc.Width = width;
            desc.Height = height;
            desc.Usage = D3D11_USAGE_STAGING;
            desc.BindFlags = 0;
            desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
            desc.MiscFlags = 0;
            staging = nullptr;
            check_hresult(gpu->CreateTexture2D(&desc, nullptr, staging.put()));
            stagingSize = size;
        }
        const size_t stride = static_cast<size_t>(size.Width) * 4;
        pixels.resize(stride * size.Height);
        const D3D11_BOX content{0, 0, 0, width, height, 1};
        context->CopySubresourceRegion(staging.get(), 0, 0, 0, 0, source.get(), 0, &content);
        D3D11_MAPPED_SUBRESOURCE mapped{};
        check_hresult(context->Map(staging.get(), 0, D3D11_MAP_READ, 0, &mapped));
        if (!mapped.pData || mapped.RowPitch < stride) {
            context->Unmap(staging.get(), 0);
            throw std::runtime_error("Mapped capture texture is smaller than the validated content.");
        }
        const auto data = static_cast<const char*>(mapped.pData);
        for (int row = 0; row < size.Height; ++row) {
            std::memcpy(pixels.data() + row * stride, data + row * mapped.RowPitch, stride);
        }
        context->Unmap(staging.get(), 0);
        frame.Close();
        video.write(pixels.data(), pixels.size());
        frames << offset << ',' << size.Width << ',' << size.Height << ',' << (pts - start) / 10 << '\n';
        offset += pixels.size();
        ++frameCount;
    }
    const auto stopped = Clock100ns();
    activeClicks = nullptr;
    session.Close();
    pool.Close();
    audio.Drain(pcm, packets, start);
    check_hresult(audio.client->Stop());
    size_t clickCount{};
    for (const auto& click : collector.clicks) {
        if (click.clock < start || click.clock >= end) continue;
        const auto& rect = click.geometry.rect;
        clicks << (click.clock - start) / 10 << ',' << click.point.x << ',' << click.point.y << ','
            << rect.left << ',' << rect.top << ',' << rect.right << ',' << rect.bottom << ','
            << click.geometry.dpi << ','
            << double(click.point.x - rect.left) / (rect.right - rect.left) << ','
            << double(click.point.y - rect.top) / (rect.bottom - rect.top) << '\n';
        ++clickCount;
    }
    video.close();
    frames.close();
    geometryLog.close();
    clicks.close();
    pcm.close();
    packets.close();
    summary << "start_qpc_100ns=" << start << "\nactual_stop_us=" << (stopped - start) / 10
        << "\nrequested_duration_us=" << (end - start) / 10 << "\nwindow_closed=" << closed.load()
        << "\ncursor_excluded=" << cursorExcluded << "\nframe_count=" << frameCount
        << "\nknown_discarded_frames=" << discardedFrames
        << "\nundersized_surface_frames=" << undersizedSurfaces << "\nclick_count=" << clickCount
        << "\nclick_buffer_error=" << collector.allocationFailed << '\n';
    summary.close();
    if (!frameCount || !audio.offset || collector.allocationFailed) {
        throw std::runtime_error("Capture is incomplete. Inspect session.txt and source files.");
    }
}

BOOL CALLBACK FindFixture(HWND window, LPARAM data) {
    wchar_t title[256]{};
    GetWindowTextW(window, title, ARRAYSIZE(title));
    if (IsWindowVisible(window) && !IsIconic(window)
        && std::wstring_view(title).starts_with(L"ZoopRec V01 窗口录制测试")) {
        auto& matches = *reinterpret_cast<std::pair<HWND, unsigned>*>(data);
        matches.first = window;
        ++matches.second;
    }
    return TRUE;
}

int wmain(int argc, wchar_t** argv) {
    try {
        const auto mode = argc > 1 ? std::wstring_view(argv[1]) : std::wstring_view{};
        const auto fixture = argc == 3 && mode == L"--fixture";
        if (!fixture && !(argc == 4 && mode == L"--record")) {
            std::cout << "Usage: capture --record <window-handle-hex> <new-output-directory>\n"
                         "       capture --fixture <new-output-directory>\n"
                         "Click a blank area in the target to start. Uses the default audio input for 30 seconds.\n";
            return argc == 2 && mode == L"--help" ? 0 : 2;
        }
        check_bool(SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2));
        init_apartment();
        if (fixture) {
            std::pair<HWND, unsigned> matches{};
            check_bool(EnumWindows(FindFixture, reinterpret_cast<LPARAM>(&matches)));
            if (matches.second != 1) {
                throw std::runtime_error("Open exactly one visible ZoopRec V01 fixture window.");
            }
            Record(matches.first, argv[2], 30);
        } else {
            size_t parsed{};
            const std::wstring handle = argv[2];
            const auto number = std::stoull(handle, &parsed, 16);
            if (parsed != handle.size() || !number) throw std::runtime_error("Invalid hexadecimal window handle.");
            Record(reinterpret_cast<HWND>(number), argv[3], 30);
        }
        std::cout << "Capture files written.\n";
        return 0;
    } catch (const hresult_error& error) {
        std::cerr << "Capture failed (0x" << std::hex << uint32_t(error.code().value) << "): "
                  << to_string(error.message()) << '\n';
    } catch (const std::exception& error) {
        std::cerr << "Capture failed: " << error.what() << '\n';
    }
    return 1;
}
