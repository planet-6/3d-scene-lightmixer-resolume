#pragma once
// Planet6 LightPassMixer v4: FFGL source plugin, ki iz paketa .lpack (Blender light passi)
// v realnem casu zmesa sceno kot luckarska miza.
//
// Model (kot grandMA3 / MagicQ):
//  - skupine so playbacki: Dimmer, barva, Flash, stikala FX A / FX B / Col FX;
//  - dva dimmer FX slota (Form, Rate, Size, Phase, Width, Dir) in en barvni FX (palete v OKLab),
//    dodeljena skupinam s stikali; vrstni red izbire = skupine po vrsti;
//  - Master, Blackout, Exposure, Tonemap, Fade (lamp fade vseh sprememb).
//
// Postavitev parametrov je od v4 ZAMRZNJENA: samo dodajanje na konec ali v rezervna mesta;
// imena, tipi, skupine in privzete vrednosti se ne spreminjajo (Arena jih shrani po indeksu;
// tabela je v tools/params_v4.txt, lokalno orodje za razvoj, ni v gitu).
// Edina izjema (v4.3, Gregorjeva odlocitev 21. 12. 2026): Color A in B sta iz RGB postala HSBA
// izbirnika na istem mestu (z rezervnima mestoma bloka); clipi iz v4.0-v4.2 nalozijo napacni barvi A/B.
//
// Pravila za hitrost (preverja tools/perf_lint.py, lokalno orodje za razvoj, ni v gitu):
//  - v vrocih odsekih (PERF-HOT-BEGIN/END) ni alokacij, branja GL stanja, logiranja, I/O ali zaklepanja;
//  - vrednosti parametrov so std::atomic<float> (setterje Arena klice iz MIDI/OSC niti);
//  - passi so ena 2D array tekstura RGB9E5, deljena med vsemi instancami iste scene;
//  - vsi efekti in barve se racunajo na CPU na pass (najvec 64 vrednosti), shader samo sesteje
//    prizgane passe; ko se nic ne spremeni, samo kopiramo predpomnjeno sliko;
//  - paket precej manjsi od kompozicije: vsota v locljivosti paketa, nato ena povecava (dvoprehodno);
//  - GL stanje beremo samo za dvoprehodno mesanje (HostStateAllowsTwoPass, izven PERF-HOT), in to samo,
//    ko je kompozicija dovolj vecja od paketa; sicer so GL klici isti kot v v4.1.

#include <FFGLSDK.h>

#include <atomic>
#include <chrono>
#include <mutex>
#include <string>

#include "Effects.h"
#include "LoopPlayer.h"
#include "SceneCache.h"

struct MixTarget;// vmesna tekstura dvoprehodnega mesanja (LightPassMixer.cpp)
struct LoopShare;// predvajalnik loopa, deljen med instancami iste scene (LightPassMixer.cpp)

class LightPassMixer : public CFFGLPlugin
{
public:
	static const int kMaxLayers = 64;
	static const int kMaxGroups = 8;
	static constexpr float kFadeOff = 0.005f;// Fade pod 5 ms = brez glajenja (enak prag za izpis "Off")

	// ---- postavitev parametrov v4 (po funkciji, ne po skupini; glej tools/params_v4.txt)
	//  1. vrh (brez skupine):    Scene, Master, Blackout, Fade, All Color (RGB) in All Color Mix (od v4.3.2 skrita, brez ucinka),
	//                            Scene Fade, Loop (nekdanje rezervno mesto)
	//  2. trakovi (brez skupine): za vsako od 8 skupin Dimmer in pod njim barva (HSBA)
	//  3. skupina "FX A", "FX B": nastavitve efekta (+2 rezervni), nato 8 stikal clanstva
	//  4. skupina "Color FX":    nastavitve barvnega FX, Color A in B (HSBA izbirnika), nato 8 stikal
	//  5. skupina "Flash":       8 stikal (+1 rezervno)
	//  6. skupina "Output":      Exposure, Tonemap, Dither, Loop Sync (nove globalne nastavitve gredo na konec)
	enum TopParam : unsigned int
	{
		P_SCENE = 0,
		P_MASTER,
		P_BLACKOUT,
		P_FADE,
		P_ALL_R,  // nekdanja splosna barva (RGB): od v4.3.2 skrita in brez ucinka, mesto ostane
		P_ALL_G,
		P_ALL_B,
		P_ALL_MIX,// nekdanji All Color Mix: od v4.3.2 skrit in brez ucinka
		P_SCENE_FADE,// pretapljanje ob menjavi scene v sekundah (0 = rez); nekdanje "Spare 1"
		P_LOOP,      // animiran loop (.lanim poleg .lpack) vklopljen; nekdanje skrito "Spare 2"
		P_TOP_COUNT
	};
	// ---- trak skupine (8x): dimmer in barvni izbirnik (Arena ga narise za 4 zaporedne H/S/B/A)
	enum StripParam : unsigned int
	{
		S_DIMMER = 0,
		S_HUE,
		S_SAT,
		S_BRI,
		S_ALPHA,
		S_COUNT
	};
	// ---- dimmer FX (2 bloka): nastavitve, rezerva, stikala clanstva
	enum FxParam : unsigned int
	{
		F_FORM = 0,
		F_RATE,
		F_SIZE,
		F_PHASE,
		F_WIDTH,
		F_DIR,
		F_SPARE1,
		F_SPARE2,
		F_MEMBERS,// prvo od 8 stikal (G1..G8)
		F_COUNT = F_MEMBERS + kMaxGroups
	};
	// ---- barvni FX: nastavitve, Color A in B, stikala clanstva
	// v4.3: Color A in B sta barvna izbirnika (4 zaporedni H/S/B/A, kot trakovi); prej 2x RGB
	// (3 drsniki, Arena zanje ne narise izbirnika) in 2 rezervni mesti. Indeksi ostalih se ne premaknejo.
	enum ColParam : unsigned int
	{
		C_MODE = 0,
		C_PALETTE,
		C_RATE,
		C_PHASE,
		C_SIZE,
		C_A_HUE,// paleta A-B: iz Color A v Color B
		C_A_SAT,
		C_A_BRI,
		C_A_ALPHA,// Arena ga potrebuje za izbirnik, plugin ga ne uporablja
		C_B_HUE,
		C_B_SAT,
		C_B_BRI,
		C_B_ALPHA,
		C_MEMBERS,
		C_COUNT = C_MEMBERS + kMaxGroups
	};
	// ---- Flash: 8 stikal in rezerva
	enum FlashParam : unsigned int
	{
		L_MEMBERS = 0,
		L_SPARE1  = kMaxGroups,
		L_COUNT
	};
	// ---- izhod
	enum OutParam : unsigned int
	{
		O_EXPOSURE = 0,
		O_TONEMAP,
		O_DITHER,
		O_LOOP_SYNC,// v4.2: Free (lastni fps loopa) ali dolzina loopa v taktu (1/2 beat ... 4 bars)
		O_COUNT
	};
	static const unsigned int kStripBase = P_TOP_COUNT;
	static const unsigned int kFxBase    = kStripBase + kMaxGroups * S_COUNT;
	static const unsigned int kColBase   = kFxBase + 2 * F_COUNT;
	static const unsigned int kFlashBase = kColBase + C_COUNT;
	static const unsigned int kOutBase   = kFlashBase + L_COUNT;
	static const unsigned int kNumParams = kOutBase + O_COUNT;

	static unsigned int StripId( int g, unsigned int p ) { return kStripBase + (unsigned int)g * S_COUNT + p; }
	static unsigned int FxId( int fx, unsigned int p ) { return kFxBase + (unsigned int)fx * F_COUNT + p; }
	static unsigned int FxMemberId( int fx, int g ) { return FxId( fx, F_MEMBERS + (unsigned int)g ); }
	static unsigned int ColId( unsigned int p ) { return kColBase + p; }
	static unsigned int ColMemberId( int g ) { return kColBase + C_MEMBERS + (unsigned int)g; }
	static unsigned int FlashId( int g ) { return kFlashBase + L_MEMBERS + (unsigned int)g; }
	static unsigned int OutId( unsigned int p ) { return kOutBase + p; }

	LightPassMixer();
	~LightPassMixer() override;

	FFResult InitGL( const FFGLViewportStruct* vp ) override;
	FFResult DeInitGL() override;
	FFResult ProcessOpenGL( ProcessOpenGLStruct* pGL ) override;
	unsigned int Resize( const FFGLViewportStruct* vp ) override;

	FFResult SetFloatParameter( unsigned int index, float value ) override;
	float GetFloatParameter( unsigned int index ) override;
	FFResult SetTextParameter( unsigned int index, const char* value ) override;
	char* GetTextParameter( unsigned int index ) override;
	char* GetParameterDisplay( unsigned int index ) override;
	void SetBeatInfo( float bpm, float barPhase ) override;

private:
	void AddRangedParam( unsigned int index, const char* name, float def, float lo, float hi );
	void AddOptionParam( unsigned int index, const char* name, const char* const* names, int count, int def );
	void AddSpareParam( unsigned int index, const char* name, const char* group );
	void AddToggleParam( unsigned int index, const char* name, bool def, const char* group );
	void AddRgbParam( unsigned int first, const char* name, float r, float g, float b, const char* group );
	void AddHsbaParam( unsigned int first, const char* name, float h, float s, float b, const char* group );
	void BeginLoad();      // hladno: ob menjavi scene
	void PumpScene();      // toplo: med nalaganjem en sloj (do 8 MiB) ali ~4 ms pasov na frame
	void EndSceneFade();   // hladno: konec pretapljanja, stara scena gre iz VRAM
	int BuildPrevLights( double dt, int count );// toplo: luci stare scene med pretapljanjem
	bool TakeGroups( const lpm::SharedScene* s );// hladno: skupine nove scene; true = enaka postavitev
	void AnnounceReady( const lpm::SharedScene* s );
	void ApplySceneNames();// hladno: prikazna imena in vidnost slotov
	void UpdateModeRows(); // hladno: vrstice, ki so smiselne samo v dolocenem nacinu (Color A/B)
	void ReleaseScene();
	bool EnsureCache();    // hladno: (re)alokacija predpomnilnika ob spremembi velikosti
	int BuildLights( double dt, int uploadedLayers );

	// Cilj 2. prehoda dvoprehodnega mesanja: FBO in viewport, kamor gre slika (hostov FBO ali predpomnilnik)
	struct OutputTarget
	{
		GLuint fbo = 0;
		GLint x    = 0;
		GLint y    = 0;
		GLint w    = 0;
		GLint h    = 0;
	};
	bool HostStateAllowsTwoPass( OutputTarget& out );// toplo: GL poizvedbe, samo ko bi dvoprehodno sploh prislo v postev
	// toplo: ali ta frame mesamo dvoprehodno; vmesno teksturo alocira ob prvi rabi, sprosti po kMixIdleSec brez rabe
	bool UpdateMixTarget( bool drawNow, int count, int prevCount, double nowSec, OutputTarget& out, bool anim = false );
	void DrawPasses( int count, int prevCount, int soft, float dither, const OutputTarget& out, float offX = 0.0f, float offY = 0.0f );

	float V( unsigned int id ) const { return values[ id ].load( std::memory_order_relaxed ); }

	// ---- animiran loop (.lanim poleg .lpack). Vse spodaj tece samo, ko je Loop vklopljen in ima scena .lanim;
	// staticen paket (ali Loop izklopljen) ne dobi ne niti, ne seje dekoderja, ne shaderja, izris je enak kot v4.1.
	void UpdateLoop( double nowSec, int animLit );// toplo: primerjave; zagon, mirovanje in priprava so hladni
	void StartLoop();                // hladno: .lanim ob paketu? prikljuci se deljenemu predvajalniku scene (ali ga zazene)
	void StopLoop();                 // hladno: odklopi se; zadnja instanca predvajalnik sprosti (GL nit ne caka)
	lpm::LoopPlayer* LoopP() const;
	bool LoopReady( std::string& why );// hladno: animProgram in tabele pravokotnikov (enkrat na .lanim)
	int SplitAnim( int count );      // toplo: prizgane luci -> animirane (animData) in ostale (staticData)
	int AnimFrame( double nowSec, double frameDt, GLuint& texY, GLuint& texC, bool& repeats );// toplo: slicica loopa ali -1
	void DrawAnimPasses( int prevCount, int soft, float dither, GLuint texY, GLuint texC, const OutputTarget& out, float offX, float offY );
	void SetAnimUniforms( GLuint prog, int prevCount, int soft, float dither, float offX, float offY );
	void DrawScene( int count, int prevCount, int soft, float dither, const OutputTarget& out, int animFrame, GLuint texY, GLuint texC,
					float offX = 0.0f, float offY = 0.0f );
	LoopShare* loopShare = nullptr;// deljen predvajalnik scene (nullptr: ni .lanim, izklopljeno ali mirovanje)
	const lpm::SharedScene* loopScene = nullptr;// scena zadnjega poskusa (en poskus na sceno in vklop)
	uint64_t loopSceneSig = 0;
	bool loopLive   = false;// predvajalnik tece in tabele so v animProgram
	bool loopKnown  = false;// layerAnim velja za to sceno (ostane tudi med mirovanjem)
	bool loopFailed = false;// napaka za to sceno: brez ponovnega poskusa do nove scene ali vklopa
	int loopGen     = -1;   // generacija predvajalnika deljene scene, za katero so tabele pripravljene
	double loopSweepAt = -1.0e9;// zadnji pregled mirovanja te instance (s), najvec vsakih kLoopSweepSec
	unsigned char layerAnim[ kMaxLayers ];// sloj ima animiran ostanek (po indeksu sloja paketa)
	float animData[ kMaxLayers * 4 ];
	float staticData[ kMaxLayers * 4 ];
	int animCount     = 0;
	int staticCount   = 0;
	int lastAnimFrame = -1;// slicica loopa zadnjega izrisa (-1 = staticen izris): del kljuca predpomnilnika
	GLuint animProgram      = 0;
	GLuint animSumProgram   = 0;// dvoprehodno (izhod vecji od paketa): animirana vsota v locljivosti paketa
	bool animSumFailed      = false;// prevod ni uspel: animacija ostane enoprehodna (en poskus na instanco)
	GLint locAnimLights     = -1;
	GLint locAnimCount      = -1;
	GLint locAnimStatic     = -1;
	GLint locAnimStaticCount = -1;
	GLint locAnimPrevLights = -1;
	GLint locAnimPrevCount  = -1;
	GLint locAnimSoft       = -1;
	GLint locAnimDither     = -1;
	GLint locAnimFragOffset = -1;
	GLint locSumAnimLights      = -1;
	GLint locSumAnimCount       = -1;
	GLint locSumAnimStatic      = -1;
	GLint locSumAnimStaticCount = -1;
	GLint locSumAnimPrevLights  = -1;
	GLint locSumAnimPrevCount   = -1;

	// Vrednosti vseh float parametrov (indeks = id). Atomic: setterji tecejo v drugi niti.
	std::atomic< float > values[ kNumParams ];
	std::atomic< bool > beatInfoSeen{ false };

	// Scena (pot nastavi host, nalaganje zacnemo v GL niti)
	std::mutex pathMutex;
	std::string pendingPath;
	int shownColorAB = -1;// -1 = se ni nastavljeno, sicer 0/1
	std::atomic< bool > sceneDirty{ false };
	std::atomic< bool > loadFailed{ false };    // zadnje nalaganje ni uspelo: isto pot lahko izberes znova
	std::atomic< uint64_t > loadedSig{ 0 };      // podpis nalozene datoteke: nov izvoz na isto pot = ponovno nalaganje
	// Nalaganje brez napredka: log, ko se 10 s klicev PumpScene noben sloj ne premakne na GPU
	double lastPump     = 0.0;// cas zadnjega klica PumpScene v sekundah
	int loadProgress    = -1; // zadnje videno stevilo slojev na GPU
	double loadStallSec = 0.0;// cas brez napredka (samo med klici PumpScene)
	bool slowLoadLogged = true;

	// Menjava scene brez crnine: dokler nova scena (nextScene) ni v celoti na GPU, risemo staro.
	lpm::SharedScene* scene     = nullptr;
	lpm::SharedScene* nextScene = nullptr;
	// Pretapljanje (Scene Fade): stara scena se risi z utezjo (1 - t), nova s t, v istem prehodu shaderja.
	lpm::SharedScene* prevScene = nullptr;
	float sceneMix  = 1.0f; // napredek pretapljanja 0..1
	bool prevLive   = false;// enaka postavitev skupin: stara scena dobi iste (zive) nivoje kot nova
	int prevFrozen  = 0;    // druga postavitev: stevilo zamrznjenih luci stare scene
	float prevFrozenLights[ kMaxLayers * 4 ];
	float prevData[ kMaxLayers * 4 ];// luci stare scene za ta frame (z utezjo)
	bool announcedReady     = false;
	int groupCount          = 0;
	int groupFirst[ kMaxGroups ];
	int groupSize[ kMaxGroups ];
	std::string groupName[ kMaxGroups ];

	// Palete v OKLab (izracunane enkrat v konstruktorju)
	lpm::Lab paletteLab[ lpm::kPaletteCount ][ lpm::kPaletteMaxStop ];

	// Stanje efektov (samo GL nit)
	float smoothGain[ kMaxLayers * 3 ];
	float fadeRef[ kMaxLayers ];// razdalja ob zacetku fade-a na pass (FadeStep)
	float fxLevel[ kMaxLayers ];
	int colIndex[ kMaxLayers ];
	float lightsData[ kMaxLayers * 4 ];// vec4 na aktiven pass: rgb gain, indeks sloja
	double beats = 0.0;
	std::chrono::steady_clock::time_point lastFrame;
	bool haveLastFrame = false;

	// Predpomnilnik izhoda
	float lastLights[ kMaxLayers * 4 ];
	int lastCount    = -1;
	int lastSoft     = -1;
	float lastDither = -1.0f;
	GLuint lastTex   = 0;
	GLuint warmTex   = 0;// tekstura scene, ki se nalaga: vezana na enoto 1, a nevzorcena (ProcessOpenGL)
	GLuint cacheFbo  = 0;
	GLuint cacheTex  = 0;
	int cacheW       = 0;
	int cacheH       = 0;
	int cacheFailW   = 0;// velikost, pri kateri alokacija predpomnilnika ni uspela (ne poskusamo vsak frame)
	int cacheFailH   = 0;
	bool cacheValid  = false;

	// GL viri
	GLuint program      = 0;
	GLuint copyProgram  = 0;
	GLuint copyWarmProgram = 0;// kopija z nevzorceno teksturo scene, ki se nalaga (warmTex)
	GLuint vao          = 0;
	GLint locLights     = -1;
	GLint locPrevLights = -1;
	GLint locPrevCount  = -1;
	GLint locCount      = -1;
	GLint locSoft       = -1;
	GLint locDither     = -1;
	GLint locFragOffset = -1;
	GLint locCopyOffset = -1;
	GLint locCopyWarmOffset = -1;

	// Dvoprehodno mesanje (paket precej manjsi od kompozicije): 1. prehod sesteje passe v locljivosti
	// paketa v vmesno teksturo (mix), 2. prehod jo enkrat poveca in naredi tonemap, sRGB in dither.
	// Vmesna tekstura je deljena med instancami v istem GL kontekstu (glej MixTarget v .cpp).
	MixTarget* mix          = nullptr;
	bool twoPassNow         = false;// ta frame dvoprehodno (UpdateMixTarget), DrawPasses se preveri velikosti
	double mixLastUse       = 0.0;  // zadnji frame, ki je mesal dvoprehodno (s)
	int mixFailW            = 0;// velikost, pri kateri alokacija ni uspela (ne poskusamo vsak frame)
	int mixFailH            = 0;
	GLuint sumProgram       = 0;
	GLuint upProgram        = 0;
	GLint locSumLights      = -1;
	GLint locSumPrevLights  = -1;
	GLint locSumCount       = -1;
	GLint locSumPrevCount   = -1;
	GLint locUpSoft         = -1;
	GLint locUpDither       = -1;
	GLint locUpFragOffset   = -1;
};
