#pragma once
// Predvajalnik animiranega ostanka (.lanim) za animirano sceno. Ustvari se samo, ko je animacija vklopljena
// in ima scena .lanim; staticen paket ga nikoli ne dobi (ne niti, ne seje dekoderja, ne pomnilnika).
//
// Zasnova (raziskava, rezultata 15 in 16):
//  - delovna nit prebere in preveri .lanim (LanimFile), preveri vezavo na .lpack (SHA-256 pikslov), ob prvi
//    zahtevi ustvari eno sejo VideoToolbox (samo strojni dekoder, izhod izrecno xf20 / xf44 v IOSurface; po
//    kIdleSessionSec brez zahtev jo zapre, pri naslednji zahtevi spet odpre) in dekodira
//    slicice vnaprej od zahtevane (samo I-slicice: vsaka slicica se dekodira sama, skok je takojsen);
//  - obroc slotov brez zaklepanja: vsak slot ima atomarno stanje, pise ga vedno samo ena stran
//    (nit: FREE -> READY; GL nit: READY -> SHOWN -> RETIRED -> FREE);
//  - brez kopiranja v GL: IOSurface -> GL_TEXTURE_RECTANGLE (ravnina 0 R16, ravnina 1 RG16), par tekstur
//    na povrsino enkrat (predpomnilnik po IOSurface, VideoToolbox krozi med nekaj povrsinami);
//  - GL nit nikoli ne caka: ce zahtevana slicica se ni dekodirana, ostane prejsnja;
//  - vsaka napaka (seja, dekodiranje, vezava) konca v stanju FAILED: plugin tiho risi staticen DC.
// Vse metode razen Acquire so hladne; Acquire je topla (vsak frame), brez alokacij in zaklepanja.

#include <FFGLSDK.h>

#include <atomic>
#include <cstdint>
#include <string>
#include <thread>

#include "LanimFile.h"
#include "LpackFile.h"

struct __CVBuffer;
struct __IOSurface;
struct OpaqueVTDecompressionSession;
struct opaqueCMFormatDescription;

namespace lpm
{
class LoopPlayer
{
public:
	enum State
	{
		STARTING = 0,// nit bere in preverja datoteko ali ustvarja sejo
		RUNNING  = 1,
		FAILED   = 2,// trajno: plugin risi staticno (razlog v Error())
	};

	LoopPlayer();
	LoopPlayer( const LoopPlayer& ) = delete;
	LoopPlayer& operator=( const LoopPlayer& ) = delete;
	~LoopPlayer();

	// Hladno: zazene nit (branje in preverba .lanim, vezava na paket, seja). Ne blokira.
	void Start( const std::string& lanimPath, const std::string& lpackPath, const LpackInfo& lpack );
	// Hladno, GL nit (aktiven kontekst): ustavi nit, sprosti povrsine, seje in GL teksture. Varno veckrat.
	// Caka na nit (do ~10 ms, med ustvarjanjem seje vec): za plugin je Dispose.
	void Stop();
	// Hladno, GL nit: GL teksture in povrsine predpomnilnika sprosti takoj, cakanje na nit in sprostitev seje
	// pa opravi locena nit za pospravljanje (GL nit ne caka). Po klicu objekta ni vec.
	static void Dispose( LoopPlayer* p );

	State GetState() const { return (State)state.load( std::memory_order_acquire ); }
	// Razlog za FAILED (veljavno, ko je stanje FAILED): napaka GL niti ali delovne niti
	const std::string& Error() const { return glError.empty() ? error : glError; }
	// Podatki .lanim (veljavno od stanja RUNNING naprej, dokler Stop)
	const LanimInfo& Info() const { return file.Info(); }

	// Toplo, GL nit: zahteva slicico `frame` (po modulu stevila slicic) in vrne teksturi prikazane slicice:
	// zahtevane, ce je dekodirana, sicer najnovejse dekodirane, ki ni novejsa od zahtevane (ali dosedanje).
	// `next`: slicica, ki jo bo plugin zahteval ob naslednjem izhodnem frame-u (iz ure in casa frame-a);
	// nit jo dekodira vnaprej (ce je enaka `frame`, gostitelj je hitrejsi od loopa: se frame + 1).
	// false: se nobene slicice (ali FAILED).
	bool Acquire( int frame, int next, GLuint& texY, GLuint& texC, int& shown );

	// Statistika za teste (GL nit)
	struct Stats
	{
		long requests    = 0;// klici Acquire z novo zahtevano slicico
		long late        = 0;// zahtevana slicica se ni bila dekodirana (prikazana prejsnja)
		long decoded     = 0;// dekodirane slicice (nit)
		long decodeErrors = 0;
		long surfaces    = 0;// povrsine v predpomnilniku tekstur
		double hashMs    = 0.0;// cas preverbe vezave na paket
	};
	Stats GetStats() const;

	// Samo za teste (harness): vbrizgane napake. 1 = seja se ne ustvari, 2 = vsaka slicica od 5. naprej
	// je napaka dekoderja, 3 = pocasen dekoder (40 ms na slicico), 4 = pokvarjeni podatki slicic,
	// 5 = napacen hash paketa. 0 = brez.
	static void SetTestFault( int kind );
	static constexpr double kIdleSessionSec = 3.0;// brez klica Acquire toliko s: nit zapre sejo dekoderja
	// Samo za teste: zivi predvajalniki, tekoce niti in odprte seje dekoderja (vse instance skupaj)
	static int LiveCount();
	static int ThreadCount();
	static int SessionCount();

private:
	// Vsak slot drzi eno dekodirano povrsino (profil 75 atlas ~8 MB, profil 100 4:4:4 ~28 MB) in steje v pomnilnik
	// dekoderja: toliko, kolikor je nujno: prikazana, naslednja (dekodirana vnaprej, dekodiranje 2 do 8 ms)
	// in zamenjana, ki ostane se en klic Acquire in vsaj kRetireSec (naslednji izhodni frame: gostitelj je izris
	// prejsnjega frame-a takrat ze poslal GPU, preden jo dekoder spet dobi). Cas, ker predvajalnik klice vec
	// instanc iste scene v istem frame-u.
	static const int kRetire          = 1;
	static constexpr double kRetireSec = 0.008;
	static const int kSlots           = 3;
	static const int kCache  = 16;


	enum SlotState
	{
		SLOT_FREE = 0,
		SLOT_READY,  // dekodiran, se ni prikazan
		SLOT_SHOWN,  // trenutno prikazan
		SLOT_RETIRED,// zamenjan, sprosti se po kRetire klicih
	};
	struct Slot
	{
		std::atomic< int > state{ SLOT_FREE };
		std::atomic< int > frame{ -1 };// nit ga bere tudi pri slotih, ki jih GL nit sprosca
		__CVBuffer* pb   = nullptr;
		long retiredAt   = 0;
		double retiredTime = 0.0;
	};
	struct CacheEntry
	{
		__IOSurface* surf = nullptr;
		GLuint tex[ 2 ]   = { 0, 0 };
		long lastUse      = 0;
	};

	void Run( std::string lanimPath, std::string lpackPath, LpackInfo lpack );
	bool CreateSession( std::string& err );
	void DestroySession();
	bool DecodeInto( int frame, Slot& slot );
	int Back( int f, int frame ) const { return ( frame - f + nFrames ) % nFrames; }// koliko je f za frame (0 = enaka)
	int FindSurface( __IOSurface* surf );
	int BindSurface( __CVBuffer* pb );// hladno: nova povrsina dobi par tekstur
	void ReleaseSlot( Slot& s );
	void ReleaseGL();// GL nit: teksture in povrsine predpomnilnika
	friend struct LoopPlayerCallback;

	LanimFile file;
	std::thread worker;
	std::atomic< bool > cancel{ false };
	std::atomic< int > state{ STARTING };
	std::atomic< int > want{ 0 };// zahtevana slicica | naslednja << 16 (GL nit -> nit)
	std::atomic< long > requestCount{ 0 };// stevec klicev Acquire (nit: seja sele ob prvi zahtevi, zapre se v mirovanju)
	int nFrames = 1;             // stevilo slicic (nit ga nastavi pred RUNNING)
	std::atomic< long > decodedCount{ 0 };
	std::atomic< long > errorCount{ 0 };
	std::string error;  // pise samo delovna nit (pred FAILED) ali Stop po koncu niti
	std::string glError;// pise samo GL nit
	double hashMs = 0.0;
	void* wake    = nullptr;// dispatch_semaphore_t: GL nit zbudi nit ob novi zahtevi

	OpaqueVTDecompressionSession* session = nullptr;
	const opaqueCMFormatDescription* format = nullptr;
	__CVBuffer* lastImage = nullptr;// izhod callbacka (nit dekodiranja)
	int lastStatus        = 0;

	Slot slots[ kSlots ];
	int shownSlot = -1;
	CacheEntry cache[ kCache ];
	int cacheCount = 0;
	long tick      = 0;// stevec klicev Acquire (GL nit)
	int lastWant   = -1;
	int lastNext   = -1;
	long requests  = 0;
	long late      = 0;
	int planeW[ 2 ] = { 0, 0 };
	int planeH[ 2 ] = { 0, 0 };
};

}// namespace lpm
