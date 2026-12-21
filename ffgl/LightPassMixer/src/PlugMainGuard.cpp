// Varovalo pred sesutjem Arene ob nalaganju in sproscanju plugina (v4.3.1).
//
// FFGL SDK ima en skupen "prototip" plugina (s_pPrototype v FFGL.cpp), iz katerega host bere
// opise parametrov (ime, tip, privzeto vrednost ...). FF_DEINITIALISE ga izbrise, branje pa ni
// zaklenjeno. Arena plugin med delom veckrat naloži in sprosti (v dnevniku izbruhi
// "Loading plugin"), vse naloge iste binarke si delijo en prototip, opise pa bere iz vec niti
// hkrati. Ce ena nit prototip izbrise, medtem ko ga druga bere, druga bere sproscen pomnilnik in
// Arena se sesuje v plugMain (EXC_BAD_ACCESS, 21. 12. 2026).
//
// Popravek brez spremembe SDK (je git submodul): CMake SDK-jev plugMain preimenuje v SdkPlugMain
// (samo v FFGLSDK.cpp), tukaj pa je pravi izvozeni plugMain, ki:
//  - FF_DEINITIALISE ne poslje naprej: prototip ostane do konca procesa (en objekt, nekaj deset KB),
//    zato kazalec nanj nikoli ne kaze na sproscen pomnilnik. Posledica: SDK-jev deInitialise() in z
//    njim knjiznicni "deinitialise" klic iz CFFGLPluginInfo se nikoli ne izvedeta. Ta plugin takega
//    klica nima; ce ga kdaj doda, tukaj ne bo poklican (sprosti vire drugje);
//  - prototip ustvari natanko enkrat, pod mutexom, pred prvim klicem kateregakoli ukaza. SDK ga sicer
//    ustvari tudi sam (brez zaklepanja), ce host vprasa po parametrih pred FF_INITIALISE_V2; ko
//    prototip ze obstaja, se ta pot v SDK-ju nikoli ne izvede.
// Po prvi inicializaciji vsak klic prebere samo eno atomarno zastavico (vroca pot ostane enaka).

#include <FFGLSDK.h>

#include <atomic>
#include <mutex>

extern "C" FFMixed SdkPlugMain( FFUInt32 functionCode, FFMixed inputValue, FFInstanceID instanceID );

namespace
{
std::atomic< bool > g_prototypeReady{ false };
std::mutex g_initMutex;

// Ustvari prototip enkrat (SDK initialise prek FF_INITIALISE_V2). Vrne rezultat SDK-ja, ce je ta
// klic inicializacijo res izvedel, sicer FF_SUCCESS.
FFMixed EnsurePrototype( FFMixed inputValue )
{
	FFMixed result;
	result.UIntValue = FF_SUCCESS;
	std::lock_guard< std::mutex > lock( g_initMutex );
	if( g_prototypeReady.load( std::memory_order_relaxed ) )
		return result;
	result = SdkPlugMain( FF_INITIALISE_V2, inputValue, nullptr );
	if( result.UIntValue == FF_SUCCESS )
		g_prototypeReady.store( true, std::memory_order_release );
	return result;
}
}// namespace

extern "C" __attribute__( ( visibility( "default" ) ) ) FFMixed plugMain( FFUInt32 functionCode, FFMixed inputValue, FFInstanceID instanceID )
{
	if( functionCode == FF_DEINITIALISE )
	{
		FFMixed ok;
		ok.UIntValue = FF_SUCCESS;
		return ok;
	}
	const bool ready = g_prototypeReady.load( std::memory_order_acquire );
	if( functionCode == FF_INITIALISE_V2 )
	{
		if( ready )
		{
			FFMixed ok;
			ok.UIntValue = FF_SUCCESS;
			return ok;
		}
		return EnsurePrototype( inputValue );
	}
	if( !ready )
	{
		FFMixed none;
		none.PointerValue = nullptr;
		EnsurePrototype( none );// ce ne uspe, SDK spodaj vrne svojo napako kot doslej
	}
	return SdkPlugMain( functionCode, inputValue, instanceID );
}
