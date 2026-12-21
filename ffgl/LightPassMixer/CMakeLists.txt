# Planet6 LightPassMixer: FFGL source plugin (univerzalni macOS bundle) in testni host.
# Gradnja:
#   cmake -S ffgl/LightPassMixer -B ffgl/LightPassMixer/build -DCMAKE_BUILD_TYPE=Release
#   cmake --build ffgl/LightPassMixer/build -j
cmake_minimum_required(VERSION 3.20)
set(CMAKE_OSX_ARCHITECTURES "arm64;x86_64" CACHE STRING "")
set(CMAKE_OSX_DEPLOYMENT_TARGET "10.15" CACHE STRING "")
# Razlicica plugina: en vir za Info.plist (CFBundleShortVersionString, CFBundleVersion) in za
# skripto za izdajo (tools/make_release.sh, lokalno orodje za razvoj, ni v gitu), ki preveri, da se ujema z oznako izdaje.
project(LightPassMixer VERSION 4.3.3 LANGUAGES C CXX OBJCXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_EXPORT_COMPILE_COMMANDS ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

set(FFGL_SDK ${CMAKE_CURRENT_SOURCE_DIR}/../sdk/source/lib)
# Opozorila SDK niso nasa, ne skrivajmo pa svojih. SDK-jev plugMain se tu preimenuje v SdkPlugMain;
# izvozeni plugMain je v src/PlugMainGuard.cpp (varovalo pred sesutjem ob sproscanju plugina).
set_source_files_properties(${FFGL_SDK}/FFGLSDK.cpp PROPERTIES COMPILE_OPTIONS "-w" COMPILE_DEFINITIONS "plugMain=SdkPlugMain")

add_library(LightPassMixer MODULE
  src/LightPassMixer.cpp
  src/LanimFile.cpp
  src/LoopPlayer.cpp
  src/LpackFile.cpp
  src/SceneCache.cpp
  src/BeatClock.cpp
  src/PlugMainGuard.cpp
  ${FFGL_SDK}/FFGLSDK.cpp
)
target_include_directories(LightPassMixer PRIVATE ${FFGL_SDK} src)
target_compile_definitions(LightPassMixer PRIVATE TARGET_OS_MAC=1 GL_SILENCE_DEPRECATION $<$<CONFIG:Release>:NDEBUG=1>)
target_compile_options(LightPassMixer PRIVATE -O2 -Wall -Wno-unused-parameter -Wno-deprecated-declarations)
target_link_libraries(LightPassMixer PRIVATE "-framework OpenGL" "-framework AppKit" "-framework VideoToolbox" "-framework CoreMedia" "-framework CoreVideo" "-framework IOSurface")
set_target_properties(LightPassMixer PROPERTIES
  OUTPUT_NAME "Planet6 LightPassMixer"
  BUNDLE TRUE
  BUNDLE_EXTENSION bundle
  MACOSX_BUNDLE_INFO_PLIST ${CMAKE_CURRENT_SOURCE_DIR}/Info.plist.in
  MACOSX_BUNDLE_SHORT_VERSION_STRING ${PROJECT_VERSION}
  MACOSX_BUNDLE_BUNDLE_VERSION ${PROJECT_VERSION}
)
# Ad-hoc podpis celega bundla po vsakem buildu. Linker podpise samo binarno datoteko, zato
# podpis bundla ni veljaven in novejsi macOS tak bundle ob nalaganju v Areno zavrne.
add_custom_command(TARGET LightPassMixer POST_BUILD
  COMMAND codesign --force --sign - "$<TARGET_BUNDLE_DIR:LightPassMixer>"
  VERBATIM)

# Testni host in Debug bundle sta orodji za razvoj; harness ni v gitu, zato ju zgradimo samo,
# ce je na disku (svez klon zgradi samo plugin).
if(EXISTS "${CMAKE_CURRENT_SOURCE_DIR}/../harness/lpm_harness.mm")

# Testni host: nalozi bundle prek plugMain v nevidnem OpenGL 4.1 kontekstu,
# preveri sliko in meri cas GPU/CPU ter pomnilnik.
add_executable(lpm_harness ../harness/lpm_harness.mm src/BeatClock.cpp src/LanimFile.cpp src/LpackFile.cpp src/LoopPlayer.cpp)
target_include_directories(lpm_harness PRIVATE ${FFGL_SDK} src)
target_compile_definitions(lpm_harness PRIVATE TARGET_OS_MAC=1 GL_SILENCE_DEPRECATION)
target_compile_options(lpm_harness PRIVATE -O2 -Wall -Wno-deprecated-declarations)
target_link_libraries(lpm_harness PRIVATE "-framework OpenGL" "-framework Foundation" "-framework VideoToolbox" "-framework CoreMedia" "-framework CoreVideo" "-framework IOSurface")
set_target_properties(lpm_harness PROPERTIES OSX_ARCHITECTURES "arm64")

# Debug razlicica samo za test: SDK z FFGL_DEBUG po vsakem klicu preveri,
# da plugin pusti GL v privzetem stanju (assert). Ne namescaj v Areno.
add_library(LightPassMixerDebug MODULE
  src/LightPassMixer.cpp
  src/LanimFile.cpp
  src/LoopPlayer.cpp
  src/LpackFile.cpp
  src/SceneCache.cpp
  src/BeatClock.cpp
  src/PlugMainGuard.cpp
  ${FFGL_SDK}/FFGLSDK.cpp
)
target_include_directories(LightPassMixerDebug PRIVATE ${FFGL_SDK} src)
target_compile_definitions(LightPassMixerDebug PRIVATE TARGET_OS_MAC=1 GL_SILENCE_DEPRECATION FFGL_DEBUG=1)
target_compile_options(LightPassMixerDebug PRIVATE -O1 -g -UNDEBUG -Wno-deprecated-declarations)
target_link_libraries(LightPassMixerDebug PRIVATE "-framework OpenGL" "-framework AppKit" "-framework VideoToolbox" "-framework CoreMedia" "-framework CoreVideo" "-framework IOSurface")
set_target_properties(LightPassMixerDebug PROPERTIES
  OUTPUT_NAME "Planet6 LightPassMixer Debug"
  BUNDLE TRUE
  BUNDLE_EXTENSION bundle
  OSX_ARCHITECTURES "arm64"
  MACOSX_BUNDLE_INFO_PLIST ${CMAKE_CURRENT_SOURCE_DIR}/Info.plist.in
  MACOSX_BUNDLE_SHORT_VERSION_STRING ${PROJECT_VERSION}
  MACOSX_BUNDLE_BUNDLE_VERSION ${PROJECT_VERSION}
)
add_custom_command(TARGET LightPassMixerDebug POST_BUILD
  COMMAND codesign --force --sign - "$<TARGET_BUNDLE_DIR:LightPassMixerDebug>"
  VERBATIM)

else()
  message(STATUS "ffgl/harness/lpm_harness.mm not found: building the plugin only (no lpm_harness, no Debug bundle)")
endif()
