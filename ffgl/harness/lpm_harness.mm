// Testni host za Planet6 LightPassMixer.
//
// Nalozi FFGL bundle prek plugMain (kot Arena), v nevidnem OpenGL 4.1 Core kontekstu.
// Nacini:
//   lpm_harness effects                              testi phaser jedra, barv in ure (brez GL)
//   lpm_harness params <bundle>                      tabela parametrov (za zascito zamrznitve)
//   lpm_harness render <bundle> <lpack> <out.raw> [W H]
//        privzete nastavitve (vse luci bele, polna moc), shrani float32 RGB (vrstice od spodaj):
//        out.raw (predpomnilnik), out.raw.direct (neposreden izris), out.raw.color (barvni test)
//   lpm_harness scenarios <bundle> <lpack> <bad.lpack>
//        popravki iz pregleda kode: prekrivajoce skupine, zastoj, ponovni vklop sloja, Live, konec fade-a, nizek fps
//   lpm_harness lifecycle <bundle> <lpack> [cycles]
//        ustvari/nalozi/unici instanco veckrat in preveri, da poraba pomnilnika ne raste
//   lpm_harness bench <bundle> <lpack> [W H frames instances reloads scenario]
//        scenario 0: animirani efekti v vseh skupinah (najslabsi primer), 1: samo ena skupina,
//        2: staticen look (vse prizgano, nic se ne spreminja)
//        meri GPU in CPU cas na frame, nalaganje, ponovno nalaganje in pomnilnik
//   lpm_harness twopass <bundle> <lpack> [lpackB|-] [nohoststate]
//        dvoprehodno mesanje (720p paket v 4K kompoziciji): razlika do enoprehodnega, prag, stanje hosta
//        (blend, scissor, maska; brez z nohoststate), viewport z zamikom, Scene Fade (lpackB = ista vsebina
//        na drugi poti), deljenje med instancami, sprostitev
//   lpm_harness lanim <lanim> <lpack> <tmpdir>
//        bralnik .lanim (LanimFile): dobra datoteka sprejeta in vezana na paket, pokvarjene zavrnjene
//        (odrezana, verzija, hash telesa, hash paketa, indeks, NAL, vnos zunaj atlasa, brez end, tuja datoteka)
//   lpm_harness loopplayer <lanim> <lpack> <ref.yuv|-> [animFrames outFps fault]
//        predvajalnik brez izrisa (P2): kadenca (animFrames slicic loopa pri izhodu outFps, prosti tek), kode v GL
//        proti ffmpeg (ref.yuv iz lanim_tool.py decode), pomnilnik procesa in dekoderja, zivljenjski cikel,
//        vbrizgana napaka fault (1 seja, 2 dekodiranje, 3 pocasen dekoder, 4 pokvarjeni podatki, 5 hash paketa);
//        LPM_FOOTPRINT=1: na koncu izpise footprint procesa po kategorijah (stderr)
//   lpm_harness hashlooks <bundle> <lpack> <W> <H> [loop -1|0|1] [animOff group,...]
//        bit-identiteta: scenariji (osnova, master, barve, FX, barvni FX, flash, tonemap, blackout) in SHA-256
//        izhodnih slicic (brez zapisa na disk); loop: parameter Loop (-1 = ne nastavi, za stare bundle),
//        animOff: skupine (1..8) z dimmerjem 0 v vseh scenarijih; izpise tudi zive predvajalnike, niti in seje
//   lpm_harness animframes <bundle> <lpack> <outdir> <frame,...> [W H]
//        animiran loop (Loop vklopljen, vse luci bele, brez ditherja): izbrane slicice loopa (testni kljuc) kot
//        surovi RGBA16F (vrstice od spodaj) v outdir/frame_K.f16, za primerjavo s formulo orodja
//   lpm_harness animpaced <bundle> <lpack> <W> <H> <fps> <seconds>
//        mirne luci, izris v taktu gostitelja (fps), cas frame-a z glFinish (povprecje, p95): strosek animiranega
//        loopa v realnem casu (pri 60 fps vsak drugi frame kopija predpomnilnika)
//   lpm_harness animbeat <bundle> <lpack> <sync 1..6> <bpm> <seconds>
//        Loop Sync na takt (P5): izhod 60 fps v realnem casu, simuliran takt gostitelja; zahtevana slicica sledi
//        udarcem (hitrost loopa), prikazana = zahtevana, skok faze takta (+0,37 s) pride na pravo slicico
//   lpm_harness loadbench <bundle> <lpackA> <lpackB> [W H dynamic fps]
//        nalaganje in menjava scene pri danem fps (privzeto 60, kot Arena): najdaljsi frame (CPU + GPU, z glFinish)
//        med prvim nalaganjem scene A, med menjavo na B (do konca pretapljanja) in poraba pomnilnika
// Izpis: ena vrstica JSON na stdout.

#import <Foundation/Foundation.h>
#include <OpenGL/OpenGL.h>
#include <OpenGL/gl3.h>
#include <OpenGL/gl3ext.h>
#include <dlfcn.h>
#include <mach/mach.h>

#include <algorithm>
#include <chrono>
#include <cmath>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#include "BeatClock.h"
#include <climits>
#include <copyfile.h>
#include <functional>
#include <memory>
#include <sys/resource.h>
#include <unistd.h>
#include <sys/stat.h>
#include <sys/time.h>
#include "Effects.h"
#include "LanimFile.h"
#include "LoopPlayer.h"
#include "LpackFile.h"
#include "ffgl/FFGL.h"

using Clock = std::chrono::steady_clock;

// CPU cas te niti v ms: steje samo opravljeno delo (plugin + gonilnik), ne cakanja in
// prekinitev, zato je stabilen tudi, ko druge aplikacije obremenjujejo racunalnik
static double ThreadCpuMs()
{
	struct timespec ts;
	clock_gettime( CLOCK_THREAD_CPUTIME_ID, &ts );
	return ts.tv_sec * 1e3 + ts.tv_nsec / 1e6;
}

static FF_Main_FuncPtr g_main = nullptr;
static void* g_bundle         = nullptr;// za testne kljuce plugina (dlsym)
static std::vector< std::string > g_logs;
static bool g_ready = false;
static int g_processFails = 0;// FF_PROCESS_OPENGL, ki ni vrnil FF_SUCCESS (meritev bi merila prazen frame)

// Vrstice loga, s katerimi plugin javi rezervno pot (predpomnilnik, shader, nalaganje, skupine,
// prosti tek ure). Testi glavne poti zahtevajo 0, sicer bi tiho merili ali primerjali rezervno pot.
// Vzorci so tocni zacetki sporocil plugina (pot paketa, npr. /Volumes/shaders/x.lpack, ne zadane);
// sporocila, kjer je pot pred vzorcem, imajo dovolj dolg rep.
static const char* const kFallbackMarkers[] = { "Planet6 LightPassMixer shader error:", "Planet6 LightPassMixer: shader link failed",
												"Planet6 LightPassMixer: InitGL failed", "Planet6 LightPassMixer: output cache allocation failed",
												"Planet6 LightPassMixer: cannot load ", "Planet6 LightPassMixer: scene has more than 8 groups",
												" are in no usable group and stay dark", " has no light groups, nothing can be lit",
												"Planet6 LightPassMixer: clock: ", " made no progress for 10 s",
												"Planet6 LightPassMixer: two-pass buffer allocation failed", " disabled, drawing the static scene: " };
static bool IsFallbackLog( const std::string& l )
{
	for( const char* m : kFallbackMarkers )
		if( l.find( m ) != std::string::npos )
			return true;
	return false;
}
static int FallbackLogs()
{
	int n = 0;
	for( const std::string& l : g_logs )
		n += IsFallbackLog( l ) ? 1 : 0;
	return n;
}
// Prve (najvec 3) vrstice rezervne poti kot JSON niz: perf_check zavrze stderr, zato gredo v porocilo
static std::string FallbackFirstJson()
{
	std::string out = "\"";
	int n           = 0;
	for( const std::string& l : g_logs )
	{
		if( !IsFallbackLog( l ) || n >= 3 )
			continue;
		if( n++ > 0 )
			out += " | ";
		for( char ch : l )
		{
			if( ch == '"' || ch == '\\' )
				out += '\\';
			out += ( (unsigned char)ch < 0x20 ) ? ' ' : ch;
		}
	}
	return out + "\"";
}
static int LogCount( const char* what )
{
	int n = 0;
	for( const std::string& l : g_logs )
		n += l.find( what ) != std::string::npos ? 1 : 0;
	return n;
}

static void LogCb( char* s )
{
	g_logs.push_back( s );
	if( std::strstr( s, "Planet6 LightPassMixer: ready" ) )
		g_ready = true;
	fprintf( stderr, "[plugin] %s\n", s );
}

static double FootprintMB()
{
	task_vm_info_data_t info;
	mach_msg_type_number_t count = TASK_VM_INFO_COUNT;
	if( task_info( mach_task_self(), TASK_VM_INFO, (task_info_t)&info, &count ) != KERN_SUCCESS )
		return -1;
	return info.phys_footprint / 1048576.0;
}

static double ResidentMB()
{
	mach_task_basic_info_data_t info;
	mach_msg_type_number_t count = MACH_TASK_BASIC_INFO_COUNT;
	if( task_info( mach_task_self(), MACH_TASK_BASIC_INFO, (task_info_t)&info, &count ) != KERN_SUCCESS )
		return -1;
	return info.resident_size / 1048576.0;
}

static bool CreateContext()
{
	CGLPixelFormatAttribute attrs[] = { kCGLPFAOpenGLProfile, (CGLPixelFormatAttribute)kCGLOGLPVersion_GL4_Core,
										kCGLPFAAccelerated, kCGLPFAColorSize, (CGLPixelFormatAttribute)24,
										(CGLPixelFormatAttribute)0 };
	CGLPixelFormatObj pf;
	GLint n = 0;
	if( CGLChoosePixelFormat( attrs, &pf, &n ) != kCGLNoError || !pf )
		return false;
	CGLContextObj ctx;
	if( CGLCreateContext( pf, nullptr, &ctx ) != kCGLNoError )
		return false;
	CGLDestroyPixelFormat( pf );
	return CGLSetCurrentContext( ctx ) == kCGLNoError;
}

static bool LoadBundle( const std::string& bundle )
{
	std::string name = bundle;
	while( !name.empty() && name.back() == '/' )
		name.pop_back();
	std::string base = name.substr( name.find_last_of( '/' ) + 1 );
	base             = base.substr( 0, base.find( ".bundle" ) );
	std::string bin  = name + "/Contents/MacOS/" + base;
	void* h          = dlopen( bin.c_str(), RTLD_NOW | RTLD_LOCAL );
	if( !h )
	{
		fprintf( stderr, "dlopen failed: %s\n", dlerror() );
		return false;
	}
	g_bundle    = h;
	g_main      = (FF_Main_FuncPtr)dlsym( h, "plugMain" );
	auto setLog = (FF_SetLogCallback_FuncPtr)dlsym( h, "SetLogCallback" );
	if( setLog )
		setLog( LogCb );
	return g_main != nullptr;
}

static FFMixed Call( FFUInt32 code, FFMixed in, FFInstanceID inst )
{
	return g_main( code, in, inst );
}

static FFMixed U( FFUInt32 v )
{
	FFMixed m;
	m.UIntValue = v;
	return m;
}
static FFMixed P( void* p )
{
	FFMixed m;
	m.PointerValue = p;
	return m;
}

struct Plugin
{
	FFInstanceID inst = nullptr;
	std::vector< std::string > names;

	bool Has( const std::string& n ) const { return std::find( names.begin(), names.end(), n ) != names.end(); }

	int Find( const std::string& n ) const
	{
		for( size_t i = 0; i < names.size(); ++i )
			if( names[ i ] == n )
				return (int)i;
		fprintf( stderr, "unknown param %s\n", n.c_str() );
		exit( 3 );
	}
	void SetF( const std::string& n, float v )
	{
		SetParameterStruct s;
		s.ParameterNumber = (FFUInt32)Find( n );
		std::memcpy( &s.NewParameterValue.UIntValue, &v, 4 );
		Call( FF_SET_PARAMETER, P( &s ), inst );
	}
	void SetText( const std::string& n, const char* v )
	{
		SetParameterStruct s;
		s.ParameterNumber                  = (FFUInt32)Find( n );
		s.NewParameterValue.PointerValue = (void*)v;
		Call( FF_SET_PARAMETER, P( &s ), inst );
	}
};

static bool InitPlugin( Plugin& pl, int w, int h )
{
	if( Call( FF_INITIALISE_V2, U( 0 ), nullptr ).UIntValue != FF_SUCCESS )
		return false;
	unsigned n = Call( FF_GET_NUM_PARAMETERS, U( 0 ), nullptr ).UIntValue;
	for( unsigned i = 0; i < n; ++i )
	{
		const char* s = (const char*)Call( FF_GET_PARAMETER_NAME, U( i ), nullptr ).PointerValue;
		pl.names.push_back( s ? std::string( s, strnlen( s, 64 ) ) : "" );
	}
	FFGLViewportStruct vp = { 0, 0, (GLuint)w, (GLuint)h };
	FFMixed r             = Call( FF_INSTANTIATE_GL, P( &vp ), nullptr );
	if( r.PointerValue == (void*)(uintptr_t)FF_FAIL || !r.PointerValue )
		return false;
	pl.inst = r.PointerValue;
	return true;
}

struct Target
{
	GLuint fbo = 0, tex = 0;
	int w = 0, h = 0;
	void Create( int W, int H )
	{
		w = W;
		h = H;
		glGenTextures( 1, &tex );
		glBindTexture( GL_TEXTURE_2D, tex );
		glTexImage2D( GL_TEXTURE_2D, 0, GL_RGBA16F, w, h, 0, GL_RGBA, GL_HALF_FLOAT, nullptr );
		glTexParameteri( GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST );
		glBindTexture( GL_TEXTURE_2D, 0 );
		glGenFramebuffers( 1, &fbo );
		glBindFramebuffer( GL_FRAMEBUFFER, fbo );
		glFramebufferTexture2D( GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, tex, 0 );
		glBindFramebuffer( GL_FRAMEBUFFER, 0 );
	}
};

// Referencni "floor": kopija cele slike (eno branje teksture in en zapis na piksel) v locen cilj.
// GPU cas plugina primerjamo z njim, merjenim v istem zagonu: absolutni casi nihajo +-30-50 %,
// ko GPU uporabljajo druge aplikacije (Chrome, WindowServer, Arena), razmerje pa ostane stabilno.
struct FloorPass
{
	GLuint prog = 0, vao = 0, src = 0;
	Target dst, dst2;
	int flip = 0;
	bool Create( int w, int h )
	{
		const char* vs = "#version 410 core\nvoid main(){ vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2); gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0); }\n";
		const char* fs = "#version 410 core\nuniform sampler2D uSrc; out vec4 o; void main(){ o = texelFetch(uSrc, ivec2(gl_FragCoord.xy), 0); }\n";
		GLuint v = glCreateShader( GL_VERTEX_SHADER ), f = glCreateShader( GL_FRAGMENT_SHADER );
		glShaderSource( v, 1, &vs, nullptr );
		glShaderSource( f, 1, &fs, nullptr );
		glCompileShader( v );
		glCompileShader( f );
		prog = glCreateProgram();
		glAttachShader( prog, v );
		glAttachShader( prog, f );
		glLinkProgram( prog );
		GLint ok = 0;
		glGetProgramiv( prog, GL_LINK_STATUS, &ok );
		glGenVertexArrays( 1, &vao );
		std::vector< uint8_t > px( (size_t)w * h * 4 );
		for( size_t i = 0; i < px.size(); ++i )
			px[ i ] = (uint8_t)( i * 2654435761u >> 24 );
		glGenTextures( 1, &src );
		glBindTexture( GL_TEXTURE_2D, src );
		glTexImage2D( GL_TEXTURE_2D, 0, GL_RGBA8, w, h, 0, GL_RGBA, GL_UNSIGNED_BYTE, px.data() );
		glTexParameteri( GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_NEAREST );
		glBindTexture( GL_TEXTURE_2D, 0 );
		dst.Create( w, h );
		dst2.Create( w, h );
		return ok != 0;
	}
	// Iz fiksne teksture izmenicno v dva cilja (vsak izris svoj render pass, brez verige
	// odvisnosti), enako kot plugin v meritvi blokov, da sta obe strani razmerja primerljivi
	void Draw()
	{
		const Target& to  = ( flip & 1 ) ? dst2 : dst;
		const GLuint from = src;
		++flip;
		glBindFramebuffer( GL_FRAMEBUFFER, to.fbo );
		glViewport( 0, 0, to.w, to.h );
		glUseProgram( prog );
		glActiveTexture( GL_TEXTURE0 );
		glBindTexture( GL_TEXTURE_2D, from );
		glBindVertexArray( vao );
		glDrawArrays( GL_TRIANGLES, 0, 3 );
		glBindVertexArray( 0 );
		glBindTexture( GL_TEXTURE_2D, 0 );
		glUseProgram( 0 );
		glBindFramebuffer( GL_FRAMEBUFFER, 0 );
	}
};

static double g_simTime = 0.0;// simuliran cas za BPM (60 fps)

static void Frame( Plugin& pl, Target& t, float bpm )
{
	glBindFramebuffer( GL_FRAMEBUFFER, t.fbo );
	glViewport( 0, 0, t.w, t.h );
	SetBeatinfoStruct bi;
	bi.bpm      = bpm;
	double bars = g_simTime * bpm / 60.0 / 4.0;
	bi.barPhase = (float)( bars - std::floor( bars ) );
	Call( FF_SET_BEATINFO, P( &bi ), pl.inst );
	ProcessOpenGLStruct pgl = { 0, nullptr, t.fbo };
	if( Call( FF_PROCESS_OPENGL, P( &pgl ), pl.inst ).UIntValue != FF_SUCCESS )
		++g_processFails;
	glBindFramebuffer( GL_FRAMEBUFFER, 0 );
	g_simTime += 1.0 / 60.0;
}

// Najvecja poraba pomnilnika procesa med nalaganjem (vmesni medpomnilniki plugina in gonilnika)
static double g_loadFootprintPeak = 0.0;

// Nalaganje: frame-i do "ready", z merjenjem najdaljsega frame-a (upload na GPU)
static bool LoadScene( Plugin& pl, Target& t, const char* lpack, int& frames, double& maxFrameMs, double& totalMs )
{
	g_ready = false;
	pl.SetText( "Scene", lpack );
	frames     = 0;
	maxFrameMs = 0;
	auto t0    = Clock::now();
	while( !g_ready && frames < 2000 )
	{
		auto a = Clock::now();
		Frame( pl, t, 128.0f );
		glFlush();
		double ms  = std::chrono::duration< double, std::milli >( Clock::now() - a ).count();
		maxFrameMs = std::max( maxFrameMs, ms );
		g_loadFootprintPeak = std::max( g_loadFootprintPeak, FootprintMB() );// izven merjenega casa
		++frames;
		if( !g_ready )
			usleep( 1000 );// kot pri hostu: med frame-i je cas za delovno nit
	}
	glFinish();
	totalMs = std::chrono::duration< double, std::milli >( Clock::now() - t0 ).count();
	return g_ready;
}

static std::vector< float > ReadRGB( Target& t );
static double MaxDiff( const std::vector< float >& a, const std::vector< float >& b );
static double MeanVal( const std::vector< float >& a );

static double Pct( std::vector< double > v, double p )
{
	if( v.empty() )
		return 0;
	std::sort( v.begin(), v.end() );
	return v[ std::min( v.size() - 1, (size_t)( p * ( v.size() - 1 ) + 0.5 ) ) ];
}
static double Mean( const std::vector< double >& v )
{
	double s = 0;
	for( double x : v )
		s += x;
	return v.empty() ? 0 : s / v.size();
}

// ---------------------------------------------------------------- testi jedra (brez GL)
static int TestEffects()
{
	using namespace lpm;
	int fails  = 0;
	auto check = [ & ]( bool ok, const char* what ) {
		if( !ok )
		{
			fprintf( stderr, "FAIL %s\n", what );
			++fails;
		}
	};
	auto near = []( float a, float b, float eps ) { return std::fabs( a - b ) <= eps; };

	FxParams p;// privzeto: Chase, 1 beat, Size 100 %, Phase 360, Width 50 %, Fwd
	p.width = 0.0f;
	// Chase, Phase 360: na beatu b je prizgana samo fikstura b % n (korak na beat)
	for( int b = 0; b < 12; ++b )
		for( int i = 0; i < 6; ++i )
			check( FxLevel( p, b + 0.5, i, 6 ) == ( i == b % 6 ? 1.0f : 0.0f ), "chase step per beat" );
	// Rate 1/2 beata: korak dvakrat na beat
	p.rate = 0.5;
	check( FxLevel( p, 0.75, 1, 6 ) == 1.0f, "chase rate" );
	p.rate = 1.0;
	// Width = rep: prejsnja fikstura je med 0 in 1
	p.width    = 1.0f;
	float tail = FxLevel( p, 3.5, 2, 6 );
	check( tail > 0.0f && tail < 1.0f, "chase tail" );
	p.width = 0.0f;
	// Phase 0: vse fiksture hkrati
	p.phaseDeg = 0.0f;
	p.form     = FORM_PULSE;
	check( near( FxLevel( p, 4.1, 0, 6 ), FxLevel( p, 4.1, 5, 6 ), 1e-6f ), "phase 0 sync" );
	p.phaseDeg = 360.0f;
	p.form     = FORM_CHASE;
	// Back: obratni vrstni red
	p.dir = DIR_BACK;
	check( FxLevel( p, 0.5, 5, 6 ) == 1.0f && FxLevel( p, 0.5, 0, 6 ) == 0.0f, "dir back" );
	// Bounce: 0 1 2 3 2 1 0 ...
	p.dir         = DIR_BOUNCE;
	int expect[]  = { 0, 1, 2, 3, 2, 1, 0, 1 };
	for( int b = 0; b < 8; ++b )
		check( FxLevel( p, b + 0.5, expect[ b ], 4 ) == 1.0f, "dir bounce" );
	// Out: sredina najprej, simetricni fiksturi skupaj
	p.dir = DIR_OUT;
	check( FxLevel( p, 0.5, 2, 6 ) == 1.0f && FxLevel( p, 0.5, 3, 6 ) == 1.0f && FxLevel( p, 0.5, 0, 6 ) == 0.0f, "dir out" );
	check( FxLevel( p, 2.5, 0, 6 ) == 1.0f && FxLevel( p, 2.5, 5, 6 ) == 1.0f, "dir out edge" );
	// Random smer: permutacija (vsak beat natanko ena prizgana)
	p.dir = DIR_RANDOM;
	for( int b = 0; b < 6; ++b )
	{
		int on = 0;
		for( int i = 0; i < 6; ++i )
			on += FxLevel( p, b + 0.5, i, 6 ) > 0.5f;
		check( on == 1, "dir random permutation" );
	}
	p.dir = DIR_FWD;
	// Size: 0 = brez vpliva, 50 % = med 0.5 in 1
	p.size = 0.0f;
	check( FxLevel( p, 0.5, 3, 6 ) == 1.0f, "size 0" );
	p.size = 0.5f;
	check( near( FxLevel( p, 0.5, 3, 6 ), 0.5f, 1e-6f ), "size 50" );
	p.size = 1.0f;
	// Strobe: duty 5 % pri Width 0, Phase 0
	p.form     = FORM_STROBE;
	p.phaseDeg = 0.0f;
	check( FxLevel( p, 7.02, 0, 4 ) == 1.0f && FxLevel( p, 7.2, 0, 4 ) == 0.0f, "strobe duty" );
	// Strobe ne uposteva Phase in Dir: pri Phase 360 in vsaki smeri vse fiksture blisnejo hkrati,
	// prizgane natanko v oknu duty = 0.05 + 0.45 * Width na zacetku vsakega Rate, sicer ugasnjene.
	{
		const double rates[] = { 4.0, 1.0, 0.25, 0.125 };
		const float widths[] = { 0.0f, 0.5f, 1.0f };
		const int ns[]       = { 1, 6, 14, 64 };
		bool together = true, window = true;
		p.phaseDeg = 360.0f;
		for( int dir = 0; dir < DIR_COUNT; ++dir )
			for( double rate : rates )
				for( float wd : widths )
					for( int n : ns )
					{
						p.dir             = dir;
						p.rate            = rate;
						p.width           = wd;
						const double duty = 0.05 + 0.45 * (double)wd;
						// delezi Rate: tik po zacetku, tik pred koncem okna, tik po oknu, tik pred naslednjim
						const double xs[] = { 0.0005, duty - 0.001, duty + 0.001, 0.5 * ( duty + 1.0 ), 0.9995 };
						for( int k = 0; k < 9; ++k )
							for( double x : xs )
							{
								const double beats = ( (double)k + x ) * rate;
								const float expect = x < duty ? 1.0f : 0.0f;
								const float l0     = FxLevel( p, beats, 0, n );
								window             = window && l0 == expect;
								for( int i = 1; i < n; ++i )
									together = together && FxLevel( p, beats, i, n ) == l0;
							}
					}
		check( together, "strobe all fixtures together (phase 360, every dir)" );
		check( window, "strobe on exactly in the duty window of each rate" );
		p.dir   = DIR_FWD;
		p.rate  = 1.0;
		p.width = 0.0f;
		// Size 0 = brez vpliva, tudi med bliskom; Size 50 % = med 0.5 in 1
		p.size = 0.0f;
		check( FxLevel( p, 3.01, 2, 6 ) == 1.0f && FxLevel( p, 3.5, 2, 6 ) == 1.0f, "strobe size 0" );
		p.size = 0.5f;
		check( FxLevel( p, 3.01, 2, 6 ) == 1.0f && near( FxLevel( p, 3.5, 2, 6 ), 0.5f, 1e-6f ), "strobe size 50" );
		p.size = 1.0f;
		// Pulse se vedno tece cez fiksture (Phase 360): ob beatu 0 sveti fikstura 0, ob beatu 1 fikstura 1
		p.form  = FORM_PULSE;
		p.width = 0.5f;
		check( FxLevel( p, 0.05, 0, 6 ) > 0.5f && FxLevel( p, 0.05, 1, 6 ) == 0.0f, "pulse phases across fixtures (beat 0)" );
		check( FxLevel( p, 1.05, 1, 6 ) > 0.5f && FxLevel( p, 1.05, 0, 6 ) == 0.0f, "pulse phases across fixtures (beat 1)" );
		p.form     = FORM_STROBE;
		p.width    = 0.0f;
		p.phaseDeg = 0.0f;
	}
	// Wave: vrh ob udarcu, obseg 0..1
	p.form  = FORM_WAVE;
	p.width = 1.0f;
	check( FxLevel( p, 2.0, 0, 4 ) > 0.99f && FxLevel( p, 2.5, 0, 4 ) < 0.01f, "wave" );
	// Random oblika: width 0 = natanko ena na udarec
	p.form  = FORM_RANDOM;
	p.width = 0.0f;
	for( int b = 0; b < 50; ++b )
	{
		int on = 0;
		for( int i = 0; i < 6; ++i )
			on += FxLevel( p, b + 0.5, i, 6 ) > 0.5f;
		check( on == 1, "random single" );
	}

	// Barve: OKLab povratna pretvorba, bela ostane bela, rdeca iz pickerja je (1,0,0) linearno
	float rgb[ 3 ];
	OklabToLinear( LinearToOklab( 0.2f, 0.5f, 0.9f ), rgb );
	check( near( rgb[ 0 ], 0.2f, 1e-3f ) && near( rgb[ 1 ], 0.5f, 1e-3f ) && near( rgb[ 2 ], 0.9f, 1e-3f ), "oklab roundtrip" );
	OklabToLinear( PickerToOklab( 0.3f, 0.0f ), rgb );
	check( near( rgb[ 0 ], 1.0f, 1e-3f ) && near( rgb[ 1 ], 1.0f, 1e-3f ) && near( rgb[ 2 ], 1.0f, 1e-3f ), "white" );
	OklabToLinear( PickerToOklab( 0.0f, 1.0f ), rgb );
	check( near( rgb[ 0 ], 1.0f, 1e-3f ) && rgb[ 1 ] < 1e-3f && rgb[ 2 ] < 1e-3f, "red" );
	check( near( SrgbToLinear( 0.5f ), 0.2140f, 1e-3f ), "srgb" );
	// Svetlost je homogena: Lab * cbrt(k) == linearno * k
	Lab c = HexToOklab( 0x40E0FF );
	float full[ 3 ];
	OklabToLinear( c, full );
	const float k = std::cbrt( 0.25f );
	c.L *= k;
	c.a *= k;
	c.b *= k;
	OklabToLinear( c, rgb );
	check( near( rgb[ 0 ], full[ 0 ] * 0.25f, 1e-3f ) && near( rgb[ 2 ], full[ 2 ] * 0.25f, 1e-3f ), "oklab brightness scale" );
	// Paleta A-B, Step, Phase 360: sosednje fiksture izmenicno A in B, naslednji korak zamenja
	Lab ab[ 2 ] = { HexToOklab( 0xFF0000 ), HexToOklab( 0x0000FF ) };
	Lab x       = PaletteColor( ab, 2, COL_STEP, 0.5, 0, 1.0 );
	Lab y       = PaletteColor( ab, 2, COL_STEP, 0.5, 1, 1.0 );
	Lab z       = PaletteColor( ab, 2, COL_STEP, 1.5, 0, 1.0 );
	check( near( x.L, ab[ 0 ].L, 1e-6f ) && near( y.L, ab[ 1 ].L, 1e-6f ) && near( z.L, ab[ 1 ].L, 1e-6f ), "palette step" );
	// Fade: polovica poti je mesanica v OKLab
	Lab h = PaletteColor( ab, 2, COL_FADE, 0.5, 0, 0.0 );
	check( near( h.a, 0.5f * ( ab[ 0 ].a + ab[ 1 ].a ), 1e-5f ), "palette fade" );

	// Fade: barva ostane enaka (skupen faktor), konec v koncnem casu, neodvisno od svetlosti
	{
		float s[ 3 ] = { 1.0f, 0.3f, 0.0f }, zero[ 3 ] = { 0, 0, 0 }, ref = 0.0f;
		bool hueKept = true;
		int steps    = 0;
		while( s[ 0 ] > 0.0f && steps < 10000 )
		{
			FadeStep( s, zero, ref, 0.05f, 0.05f );
			if( s[ 0 ] > 1e-6f && std::fabs( s[ 1 ] / s[ 0 ] - 0.3f ) > 1e-4f )
				hueKept = false;
			++steps;
		}
		float d[ 3 ] = { 0.015f, 0.015f, 0.015f };
		float ref2   = 0.0f;
		int steps2   = 0;
		while( d[ 0 ] > 0.0f && steps2 < 10000 )
		{
			FadeStep( d, zero, ref2, 0.05f, 0.05f );
			++steps2;
		}
		check( hueKept, "fade keeps hue" );
		check( steps > 70 && steps < 110 && std::abs( steps - steps2 ) <= 2, "fade finite and level independent" );
		float u[ 3 ] = { 0, 0, 0 }, one[ 3 ] = { 1, 1, 1 }, ref3 = 0.0f;
		FadeStep( u, one, ref3, 1.0f, 1.0f );
		check( u[ 0 ] == 1.0f && ref3 == 0.0f, "fade 0 = instant" );
	}

	// Ura: barPhase od hosta, stetje taktov, prehod na BPM, ko faza miruje, BPM sanitizacija
	BeatClock::ResetForTests();
	double tsec = 100.0, beats = 0.0;
	for( int f = 0; f < 600; ++f )// 10 s pri 60 fps, 120 BPM: 20 beatov (5 taktov)
	{
		const double bars = ( f / 60.0 ) * 120.0 / 60.0 / 4.0;
		beats             = BeatClock::Update( tsec, 120.0f, (float)( bars - std::floor( bars ) ), true );
		tsec += 1.0 / 60.0;
	}
	check( std::fabs( beats - 599.0 / 60.0 * 2.0 ) < 0.02, "clock follows barPhase across bars" );
	// faza obstane: po 1 s nadaljujemo z BPM brez skoka nazaj
	const double frozenAt = beats;
	const float lastPhase = (float)( ( 599.0 / 60.0 * 2.0 / 4.0 ) - std::floor( 599.0 / 60.0 * 2.0 / 4.0 ) );
	for( int f = 0; f < 180; ++f )
	{
		beats = BeatClock::Update( tsec, 120.0f, lastPhase, true );
		tsec += 1.0 / 60.0;
	}
	check( beats > frozenAt + 3.0 && beats < frozenAt + 7.0, "clock free-runs when phase is frozen" );
	// zastoj Arene 0.6 s v prostem teku: ura mora steti ves cas (120 BPM = 1.2 beata), ne zaostati
	{
		const double before = BeatClock::Update( tsec, 120.0f, lastPhase, true );
		tsec += 0.6;
		const double after = BeatClock::Update( tsec, 120.0f, lastPhase, true );
		check( std::fabs( ( after - before ) - 1.2 ) < 1e-6, "free-run clock counts a 0.6 s stall" );
	}
	// nova instanca brez informacije hosta (pred prvim SetBeatInfo) ne sme izklopiti sinhronizacije:
	// host BPM je namenoma 60, faza tece pri 120 BPM, zato prosti tek da polovico beatov
	{
		BeatClock::ResetForTests();
		double t = 200.0, b = 0.0;
		for( int f = 0; f < 300; ++f )
		{
			const double bars = ( f / 60.0 ) * 120.0 / 60.0 / 4.0;
			b                 = BeatClock::Update( t, 60.0f, (float)( bars - std::floor( bars ) ), true );
			BeatClock::Update( t + 0.001, 0.0f, 0.0f, false );
			t += 1.0 / 60.0;
		}
		check( std::fabs( b - 299.0 / 60.0 * 2.0 ) < 0.05, "instance without host info keeps the clock in sync" );
	}
	// Nacin ure za log: LIVE takoj, prosti tek sele po 1 s, vsaka sprememba enkrat
	{
		BeatClock::ResetForTests();
		float fb = 0.0f, rb = 0.0f, rp = 0.0f;
		double t = 300.0;
		int live = 0, other = 0;
		for( int f = 0; f < 120; ++f )
		{
			const double bars = ( f / 60.0 ) * 120.0 / 60.0 / 4.0;
			BeatClock::Update( t, 120.0f, (float)( bars - std::floor( bars ) ), true );
			const int m = BeatClock::TakeModeChange( t, fb, rb, rp );
			live += m == CLOCK_LIVE;
			other += m >= 0 && m != CLOCK_LIVE;
			t += 1.0 / 60.0;
		}
		check( live == 1 && other == 0, "clock mode: live reported once, no free-run at start" );
		int freeHost = 0;
		for( int f = 0; f < 240; ++f )// faza obstane: po 1 s prosti tek, porocilo po nadaljnji 1 s
		{
			BeatClock::Update( t, 128.0f, 0.25f, true );
			freeHost += BeatClock::TakeModeChange( t, fb, rb, rp ) == CLOCK_PHASE_FROZEN;
			t += 1.0 / 60.0;
		}
		check( freeHost == 1 && fb == 128.0f, "clock mode: frozen phase reported once with host BPM" );
		BeatClock::ResetForTests();
		int noHost = 0, badBpm = 0;
		for( int f = 0; f < 90; ++f )
		{
			BeatClock::Update( t, 120.0f, 0.0f, false );
			noHost += BeatClock::TakeModeChange( t, fb, rb, rp ) == CLOCK_NO_HOST;
			t += 1.0 / 60.0;
		}
		for( int f = 0; f < 90; ++f )
		{
			BeatClock::Update( t, std::nanf( "" ), 0.5f, true );
			badBpm += BeatClock::TakeModeChange( t, fb, rb, rp ) == CLOCK_BAD_BPM;
			t += 1.0 / 60.0;
		}
		check( noHost == 1 && badBpm == 1 && fb == 120.0f, "clock mode: no host info and invalid BPM reported" );
		int badPhase = 0;
		for( int f = 0; f < 90; ++f )// veljaven BPM, faza NaN: ne "transport stopped", ampak neveljavna faza
		{
			BeatClock::Update( t, 120.0f, std::nanf( "" ), true );
			badPhase += BeatClock::TakeModeChange( t, fb, rb, rp ) == CLOCK_PHASE_INVALID;
			t += 1.0 / 60.0;
		}
		// zadnja instanca z informacijo hosta je odstranjena: ostale nimajo SetBeatInfo
		int lost = 0;
		for( int f = 0; f < 120; ++f )
		{
			BeatClock::Update( t, 120.0f, 0.0f, false );
			lost += BeatClock::TakeModeChange( t, fb, rb, rp ) == CLOCK_NO_HOST;
			t += 1.0 / 60.0;
		}
		check( badPhase == 1 && lost == 1, "clock mode: invalid phase and lost host info reported" );
	}
	// Instanca A dobiva fazo hosta pri 128 BPM, nato neha risati (bypass), B (nikoli SetBeatInfo,
	// lasten BPM 120) risa naprej: prosti tek mora teci po zadnjem BPM hosta (128), ne po 120 od B
	{
		BeatClock::ResetForTests();
		float fb = 0.0f, rb = 0.0f, rp = 0.0f;
		double t = 400.0, b = 0.0;
		for( int f = 0; f < 120; ++f )
		{
			const double bars = ( f / 60.0 ) * 128.0 / 60.0 / 4.0;
			b                 = BeatClock::Update( t, 128.0f, (float)( bars - std::floor( bars ) ), true );
			BeatClock::Update( t + 0.001, 120.0f, 0.0f, false );
			BeatClock::TakeModeChange( t, fb, rb, rp );
			t += 1.0 / 60.0;
		}
		const double stoppedAt = b, tStop = t - 1.0 / 60.0;
		int noHost = 0;
		for( int f = 0; f < 150; ++f )// 2.5 s samo B: 0.5 s bere, nato prosti tek, porocilo po 1 s
		{
			b = BeatClock::Update( t, 120.0f, 0.0f, false );
			noHost += BeatClock::TakeModeChange( t, fb, rb, rp ) == CLOCK_NO_HOST;
			t += 1.0 / 60.0;
		}
		const double expect = ( t - 1.0 / 60.0 - tStop ) * 128.0 / 60.0;
		check( noHost == 1 && fb == 128.0f && rb == 128.0f && std::fabs( ( b - stoppedAt ) - expect ) < 0.05,
			   "clock mode: bypassed host instance, free-run keeps the last host BPM" );
	}
	// Host nikoli ni poslal BPM: prosti tek po BPM instance (90), v logu "host never sent a valid BPM" (rb 0)
	{
		BeatClock::ResetForTests();
		float fb = 0.0f, rb = -1.0f, rp = 0.0f;
		double t = 500.0;
		int noHost = 0;
		for( int f = 0; f < 90; ++f )
		{
			BeatClock::Update( t, 90.0f, 0.0f, false );
			noHost += BeatClock::TakeModeChange( t, fb, rb, rp ) == CLOCK_NO_HOST;
			t += 1.0 / 60.0;
		}
		check( noHost == 1 && fb == 90.0f && rb == 0.0f, "clock mode: no host BPM ever, free-run at the instance BPM" );
	}
	// Veljaven BPM hosta 128, nato neveljaven BPM pri mirujoci fazi: prosti tek po 128, ne po 120
	{
		BeatClock::ResetForTests();
		float fb = 0.0f, rb = 0.0f, rp = 0.0f;
		double t = 600.0, b = 0.0;
		for( int f = 0; f < 60; ++f )
		{
			const double bars = ( f / 60.0 ) * 128.0 / 60.0 / 4.0;
			BeatClock::Update( t, 128.0f, (float)( bars - std::floor( bars ) ), true );
			BeatClock::TakeModeChange( t, fb, rb, rp );
			t += 1.0 / 60.0;
		}
		int badBpm        = 0;
		double before = 0.0, tBefore = 0.0;
		const double tBad = t + 1.5;// po 1 s mirujoce faze je ura prosta, merimo od 1.5 s
		for( int f = 0; f < 150; ++f )
		{
			b = BeatClock::Update( t, std::nanf( "" ), 0.5f, true );
			if( t <= tBad )
			{
				before  = b;
				tBefore = t;
			}
			badBpm += BeatClock::TakeModeChange( t, fb, rb, rp ) == CLOCK_BAD_BPM;
			t += 1.0 / 60.0;
		}
		const double rate = ( b - before ) / ( t - 1.0 / 60.0 - tBefore ) * 60.0;
		check( badBpm == 1 && fb == 128.0f && std::fabs( rate - 128.0 ) < 0.5, "clock mode: invalid BPM free-runs at the last host BPM" );
	}
	check( BeatClock::SanitizeBpm( std::nanf( "" ) ) == 120.0f && BeatClock::SanitizeBpm( 0.0f ) == 120.0f && BeatClock::SanitizeBpm( 5000.0f ) == 999.0f,
		   "sanitize bpm" );

	// Cena logike plugina na frame pri najvec lucih (64): 2 dimmer FX, barvni FX (Fade cez paleto
	// v OKLab), fade korak. Brez GL, zato je meritev stabilna tudi na obremenjenem racunalniku.
	double fxUs = 0.0;
	{
		FxParams fa, fb;
		fa.form = FORM_WAVE;
		fb.form = FORM_CHASE;
		fb.dir  = DIR_BOUNCE;
		Lab st[ kPaletteMaxStop ];
		for( int i = 0; i < kPalettes[ 1 ].count; ++i )
			st[ i ] = HexToOklab( kPalettes[ 1 ].hex[ i ] );
		static float sg[ 64 * 3 ], ref[ 64 ];
		volatile float sink = 0.0f;
		const int N         = 20000;
		const double c0     = ThreadCpuMs();
		for( int f = 0; f < N; ++f )
		{
			const double bt = f * 0.03;
			for( int k = 0; k < 64; ++k )
			{
				const float l = FxLevel( fa, bt, k, 64 ) * FxLevel( fb, bt, k, 64 );
				float rgb[ 3 ];
				OklabToLinear( MixLab( PickerToOklab( 0.1f, 0.5f ), PaletteColor( st, kPalettes[ 1 ].count, COL_FADE, bt, k, 1.0 ), 1.0f ), rgb );
				const float t[ 3 ] = { rgb[ 0 ] * l, rgb[ 1 ] * l, rgb[ 2 ] * l };
				FadeStep( sg + k * 3, t, ref[ k ], 0.1f, 0.05f );
			}
			sink = sink + sg[ 0 ];
		}
		fxUs = ( ThreadCpuMs() - c0 ) * 1000.0 / N;
	}
	printf( "{\"effects_tests_failed\": %d, \"fx_cpu_us_64_fixtures\": %.2f}\n", fails, fxUs );
	return fails ? 1 : 0;
}

// ---------------------------------------------------------------- tabela parametrov (zamrznitev)
// Izpise vrstico na parameter: indeks|ime|tip|privzeto|min|max|skupina. perf_check jo primerja s
// tools/params_v4.txt: obstojece vrstice se ne smejo spremeniti, nove se lahko samo dodajo.
static int Params( const char* bundle )
{
	if( !LoadBundle( bundle ) )
		return 2;
	if( Call( FF_INITIALISE_V2, U( 0 ), nullptr ).UIntValue != FF_SUCCESS )
		return 2;
	unsigned n = Call( FF_GET_NUM_PARAMETERS, U( 0 ), nullptr ).UIntValue;
	int bad    = 0;
	for( unsigned i = 0; i < n; ++i )
	{
		const char* name = (const char*)Call( FF_GET_PARAMETER_NAME, U( i ), nullptr ).PointerValue;
		std::string nm   = name ? std::string( name, strnlen( name, 64 ) ) : "";
		unsigned type    = Call( FF_GET_PARAMETER_TYPE, U( i ), nullptr ).UIntValue;
		FFMixed d        = Call( FF_GET_PARAMETER_DEFAULT, U( i ), nullptr );
		GetRangeStruct r;
		r.parameterNumber = i;
		r.range           = { 0.0f, 1.0f };
		Call( FF_GET_RANGE, P( &r ), nullptr );
		char group[ 64 ] = { 0 };
		GetStringStruct gs;
		gs.parameterNumber         = i;
		gs.stringBuffer.address    = group;
		gs.stringBuffer.maxToWrite = sizeof( group ) - 1;
		Call( FF_GET_PARAM_GROUP, P( &gs ), nullptr );
		const char vis = Call( FF_GET_PRAMETER_VISIBILITY, U( i ), nullptr ).UIntValue ? 'v' : 'h';
		if( type == FF_TYPE_TEXT || type == FF_TYPE_FILE )
			printf( "%u|%s|%u|%s|-|-|%s|%c\n", i, nm.c_str(), type, d.PointerValue ? (const char*)d.PointerValue : "", group, vis );
		else
		{
			float dv;
			std::memcpy( &dv, &d.UIntValue, 4 );
			printf( "%u|%s|%u|%g|%g|%g|%s|%c\n", i, nm.c_str(), type, dv, r.range.min, r.range.max, group, vis );
		}
		if( nm.empty() || nm.size() > 16 )
		{
			fprintf( stderr, "FAIL param %u name '%s' (empty or > 16 chars)\n", i, nm.c_str() );
			++bad;
		}
	}
	return bad ? 1 : 0;
}

// ---------------------------------------------------------------- render (natancnost)
static int Render( const char* bundle, const char* lpack, const char* out, int w, int h )
{
	Plugin pl;
	Target t;
	if( !LoadBundle( bundle ) || !InitPlugin( pl, w, h ) )
		return 2;
	t.Create( w, h );
	pl.SetF( "Dither", 0.0f );
	int frames;
	double maxMs, totalMs;
	if( !LoadScene( pl, t, lpack, frames, maxMs, totalMs ) )
	{
		fprintf( stderr, "scene did not load\n" );
		return 2;
	}
	// Dve poti v pluginu: neposreden izris (luci so se spremenile) in kopija iz predpomnilnika (miren frame)
	auto save = [ & ]( const std::string& path ) {
		std::vector< float > px( (size_t)w * h * 4 );
		glBindFramebuffer( GL_FRAMEBUFFER, t.fbo );
		glReadPixels( 0, 0, w, h, GL_RGBA, GL_FLOAT, px.data() );
		glBindFramebuffer( GL_FRAMEBUFFER, 0 );
		FILE* f = fopen( path.c_str(), "wb" );
		for( size_t i = 0; i < (size_t)w * h; ++i )
			fwrite( &px[ i * 4 ], 4, 3, f );
		fclose( f );
	};
	pl.SetF( "Master", 50.0f );
	Frame( pl, t, 128.0f );
	pl.SetF( "Master", 100.0f );
	Frame( pl, t, 128.0f );// spremenjeno: neposreden izris
	glClearColor( 1, 0, 1, 1 );// zapolni cilj, da kopija ne more "podedovati" prejsnje slike
	glBindFramebuffer( GL_FRAMEBUFFER, t.fbo );
	glClear( GL_COLOR_BUFFER_BIT );
	glBindFramebuffer( GL_FRAMEBUFFER, 0 );
	Frame( pl, t, 128.0f );
	Frame( pl, t, 128.0f );// mirno: kopija iz predpomnilnika
	save( std::string( out ) );
	pl.SetF( "Master", 50.0f );
	Frame( pl, t, 128.0f );
	pl.SetF( "Master", 100.0f );
	Frame( pl, t, 128.0f );
	save( std::string( out ) + ".direct" );
	// Barvni test: stebri (G1) cisto rdeci, letve (G4) dimmer 50 % (kvadratni zakon = 0.25),
	// ostalo belo. Pricakovano izracuna tools/compare_render.py --gains.
	pl.SetF( "G1 Color", 0.0f );
	pl.SetF( "G1 Color Sat", 1.0f );
	pl.SetF( "G4 Dimmer", 50.0f );
	Frame( pl, t, 128.0f );
	Frame( pl, t, 128.0f );
	save( std::string( out ) + ".color" );
	// glavna pot: noben frame ni padel, ni rezervne poti (npr. predpomnilnik ni uspel, zato "cached"
	// slika ne bi bila iz predpomnilnika), ura sledi fazi hosta (ne prosti tek po privzetem BPM)
	printf( "{\"render\": \"%s\", \"direct\": \"%s.direct\", \"width\": %d, \"height\": %d, \"process_fails\": %d, \"fallback_logs\": %d, "
			"\"fallback_first\": %s, \"clock_live\": %d, \"glerror\": %u}\n",
			out, out, w, h, g_processFails, FallbackLogs(), FallbackFirstJson().c_str(), LogCount( "clock follows the host bar phase" ) > 0 ? 1 : 0, glGetError() );
	Call( FF_DEINSTANTIATE_GL, U( 0 ), pl.inst );
	return 0;
}

// ---------------------------------------------------------------- bench (hitrost, pomnilnik)
static void LoopHooks();
static std::string LoopStatusJson();
// stevilo izrisov, ki so sli dvoprehodno (LpmTestTwoPassCounters), -1 = bundle tega nima
static long long TwoPassDraws()
{
	auto f = (void ( * )( long long*, long long* ))dlsym( g_bundle, "LpmTestTwoPassCounters" );
	long long d = -1, m = 0;
	if( f )
		f( &d, &m );
	return d;
}
static bool LoopStatus( int& frame, int& players, int& threads, int& sessions );

static int Bench( const char* bundle, const char* lpack, int w, int h, int frames, int instances, int reloads, int scenario )
{
	double fpStart = FootprintMB();
	if( !CreateContext() )
		return 2;
	if( !LoadBundle( bundle ) )
		return 2;
	std::vector< Plugin > pls( instances );
	Target t;
	for( auto& pl : pls )
		if( !InitPlugin( pl, w, h ) )
			return 2;
	t.Create( w, h );
	glFinish();
	double fpInit = FootprintMB();
	// Ogrevalni frame brez scene: prevajanje shaderja in Metal pipeline (enkratni strosek)
	auto warm0 = Clock::now();
	for( auto& pl : pls )
		Frame( pl, t, 128.0f );
	glFinish();
	double firstFrameMs = std::chrono::duration< double, std::milli >( Clock::now() - warm0 ).count();
	double fpWarm       = FootprintMB();

	int loadFrames = 0;
	double loadMaxMs = 0, loadTotalMs = 0;
	for( auto& pl : pls )
	{
		int f;
		double m, tot;
		if( !LoadScene( pl, t, lpack, f, m, tot ) )
		{
			fprintf( stderr, "scene did not load\n" );
			return 2;
		}
		loadFrames  = std::max( loadFrames, f );
		loadMaxMs   = std::max( loadMaxMs, m );
		loadTotalMs = std::max( loadTotalMs, tot );
	}
	glFinish();
	double fpLoaded = FootprintMB();
	// Animiran loop (scena z .lanim, Loop vklopljen): pocakamo, da tece, da meritev meri animiran izris
	LoopHooks();
	int loopStartFrame      = -1;
	double fpLoop           = fpLoaded;
	std::string loopRunning = "null";
	{
		int f = -1, players = 0, th = 0, se = 0;
		if( LoopStatus( f, players, th, se ) && players > 0 )
		{
			for( int i = 0; i < 400 && f < 0; ++i )
			{
				for( auto& pl : pls )
					Frame( pl, t, 128.0f );
				glFinish();
				usleep( 5000 );
				LoopStatus( f, players, th, se );
			}
			loopStartFrame = f;
			fpLoop         = FootprintMB();
			loopRunning    = LoopStatusJson();
		}
	}

	// Ponovno nalaganje iste scene (menjava scene v zivo): pomnilnik ne sme rasti
	double reloadMaxMs = 0;
	for( int r = 0; r < reloads; ++r )
	{
		int f;
		double m, tot;
		pls[ 0 ].SetText( "Scene", "" );
		Frame( pls[ 0 ], t, 128.0f );
		if( !LoadScene( pls[ 0 ], t, lpack, f, m, tot ) )
			return 2;
		reloadMaxMs = std::max( reloadMaxMs, m );
	}
	glFinish();
	double fpReloaded = FootprintMB();

	// Scenariji (imena parametrov v2)
	for( auto& pl : pls )
	{
		if( scenario == 2 )
		{
			// Staticen look (najpogostejsi primer v showu): vse prizgano, nic se ne premika
			for( int g = 0; g < 8; ++g )
			{
				pl.SetF( "G" + std::to_string( g + 1 ) + " Color", g / 8.0f );
				pl.SetF( "G" + std::to_string( g + 1 ) + " Color Sat", 0.6f );
			}
			continue;
		}
		if( scenario == 1 )
		{
			// Najlazji primer: prizgana samo ena skupina (kip), ostale ugasnjene
			for( int g = 0; g < 8; ++g )
				pl.SetF( "G" + std::to_string( g + 1 ) + " Dimmer", g == 1 ? 100.0f : 0.0f );
			continue;
		}
		// Najslabsi primer: vse skupine v FX A (Wave), lihe tudi v FX B (Chase), vse v barvnem FX
		// (Fade cez Rainbow), Fade 0.3 s, Soft tonemap: vsak frame se vse spremeni
		pl.SetF( "Fade", 0.3f );
		pl.SetF( "Tonemap", 1.0f );
		pl.SetF( "FX A Form", (float)lpm::FORM_WAVE );
		pl.SetF( "FX B Form", (float)lpm::FORM_CHASE );
		pl.SetF( "FX B Dir", (float)lpm::DIR_BOUNCE );
		pl.SetF( "Col Mode", (float)lpm::COL_FADE );
		pl.SetF( "Col Palette", 1.0f );
		for( int g = 0; g < 8; ++g )
		{
			std::string pre = "G" + std::to_string( g + 1 ) + " ";
			pl.SetF( pre + "FX A", 1.0f );
			pl.SetF( pre + "FX B", ( g % 2 ) ? 1.0f : 0.0f );
			pl.SetF( pre + "Col FX", 1.0f );
		}
	}

	// GPU cas: obroc poizvedb, rezultate beremo z zamikom, da ne ustavljamo cevovoda
	Target tAlt;// drugi cilj: vsak izris plugina gre izmenicno v t ali tAlt
	tAlt.Create( w, h );
	unsigned qCounter = 0;
	const int Q       = 8;
	GLuint q[ Q ];
	glGenQueries( Q, q );
	FloorPass floorPass;
	if( !floorPass.Create( w, h ) )
		return 2;
	std::vector< double > gpuMs, cpuMs, threadMs;
	for( int i = 0; i < 30; ++i )
		for( auto& pl : pls )
			Frame( pl, t, 128.0f );
	glFinish();
	auto wall0 = Clock::now();
	for( int i = 0; i < frames; ++i )
	{
		if( i >= Q )
		{
			GLuint64 ns = 0;
			glGetQueryObjectui64v( q[ i % Q ], GL_QUERY_RESULT, &ns );
			gpuMs.push_back( ns / 1e6 );
		}
		glBeginQuery( GL_TIME_ELAPSED, q[ i % Q ] );
		auto a = Clock::now();
		for( auto& pl : pls )
			Frame( pl, ( qCounter++ & 1 ) ? tAlt : t, 128.0f );// vsak izris v drug cilj
		cpuMs.push_back( std::chrono::duration< double, std::milli >( Clock::now() - a ).count() / instances );
		glEndQuery( GL_TIME_ELAPSED );
	}
	glFinish();
	double wallMs = std::chrono::duration< double, std::milli >( Clock::now() - wall0 ).count();

	// Zanesljiva meritev: izmenicni bloki po 100 frame-ov plugina in floor kopije, vsak z glFinish.
	// Razmerje medianih casov na frame je neodvisno od tega, koliko GPU zasedajo druge aplikacije.
	// CPU cas na frame v zanki s premorom (2 ms): GPU dohaja, vrsta ukazov ni polna in gonilnik
	// ne caka (vrtenje bi stelo kot CPU cas). Oddajo ukazov (flush) v Areni opravi host enkrat
	// na frame za vse sloje, zato je tu ne stejemo pluginu. Meja velja za mediano.
	for( int i = 0; i < 300; ++i )
	{
		// en cilj: menjava FBO na izris (nov render pass) je strosek hosta, ne plugina; prekrivanje
		// izrisov vpliva samo na GPU, ne na CPU delo pri oddaji ukazov
		const double c0 = ThreadCpuMs();
		for( auto& pl : pls )
			Frame( pl, t, 128.0f );
		threadMs.push_back( ( ThreadCpuMs() - c0 ) / instances );
		if( i % 8 == 7 )
			glFlush();
		usleep( 2000 );
	}

	// Plugin rise izmenicno v dva cilja (vsak izris svoj render pass), sicer bi tile GPU
	// zaporedne izrise v isti cilj zavrgel kot prekrite in meritev bi bila prekratka.
	std::vector< double > blockPlugin, blockFloor;
	unsigned drawCounter = 0;
	for( int b = 0; b < 7; ++b )
	{
		auto t0 = Clock::now();
		for( int i = 0; i < 100; ++i )
			for( auto& pl : pls )
				Frame( pl, ( drawCounter++ & 1 ) ? tAlt : t, 128.0f );// vsak izris v drug cilj
		glFinish();
		blockPlugin.push_back( std::chrono::duration< double, std::milli >( Clock::now() - t0 ).count() / ( 100.0 * instances ) );
		t0 = Clock::now();
		for( int i = 0; i < 100; ++i )
			floorPass.Draw();
		glFinish();
		blockFloor.push_back( std::chrono::duration< double, std::milli >( Clock::now() - t0 ).count() / 100.0 );
	}
	const double framePluginMs = Pct( blockPlugin, 0.5 ), frameFloorMs = Pct( blockFloor, 0.5 );
	double fpEnd  = FootprintMB();

	// Je meritev merila pravo pot? Po meritvi (ne vpliva na case) vsaka instanca narise se nekaj
	// frame-ov: izhod ne sme biti crn, dinamicni scenarij se mora spremeniti v vsakem frame-u
	// (sicer bi merili kopijo iz predpomnilnika), staticni v nobenem.
	const int kVerify = 8;
	int verifyChanged = 0;
	double outMeanMin = 1e9;
	{
		std::vector< float > prevPx, curPx;
		for( auto& pl : pls )
		{
			for( int i = 0; i <= kVerify; ++i )
			{
				Frame( pl, t, 128.0f );
				curPx = ReadRGB( t );
				if( i > 0 && MaxDiff( curPx, prevPx ) > 1e-4 )
					++verifyChanged;
				prevPx.swap( curPx );
			}
			outMeanMin = std::min( outMeanMin, MeanVal( prevPx ) );
		}
	}
	for( auto& pl : pls )
		Call( FF_DEINSTANTIATE_GL, U( 0 ), pl.inst );
	glFinish();
	usleep( 1000000 );// gonilnik sprosca pomnilnik z zamikom
	double fpFreed = FootprintMB();
	for( double& g : gpuMs )
		g /= instances;

	printf( "{\"mode\": \"bench\", \"width\": %d, \"height\": %d, \"frames\": %d, \"instances\": %d, "
			"\"gpu_ms_mean\": %.4f, \"gpu_ms_p95\": %.4f, \"gpu_ms_max\": %.4f, "
			"\"frame_ms\": %.4f, \"floor_frame_ms\": %.4f, \"frame_ratio\": %.3f, "
			"\"thread_cpu_ms_p50\": %.4f, \"thread_cpu_ms_p95\": %.4f, "
			"\"cpu_ms_mean\": %.4f, \"cpu_ms_p95\": %.4f, \"cpu_ms_max\": %.4f, \"fps_capacity\": %.0f, "
			"\"load_frames\": %d, \"load_total_ms\": %.1f, \"load_frame_max_ms\": %.2f, \"load_fp_peak_mb\": %.1f, "
			"\"first_frame_ms\": %.1f, \"reloads\": %d, \"reload_frame_max_ms\": %.2f, \"scenario\": %d, "
			"\"footprint_start_mb\": %.1f, \"footprint_init_mb\": %.1f, \"footprint_warm_mb\": %.1f, \"footprint_loaded_mb\": %.1f, \"footprint_reloaded_mb\": %.1f, "
			"\"footprint_end_mb\": %.1f, \"footprint_freed_mb\": %.1f, \"resident_mb\": %.1f, "
			"\"verify_frames\": %d, \"verify_changed\": %d, \"out_mean_min\": %.4f, \"process_fails\": %d, \"fallback_logs\": %d, \"fallback_first\": %s, \"glerror\": %u, "
			"\"loop_start_frame\": %d, \"footprint_loop_mb\": %.1f, \"loop_running\": %s, \"loop_end\": %s, \"twopass_draws\": %lld}\n",
			w, h, frames, instances, Mean( gpuMs ), Pct( gpuMs, 0.95 ), Pct( gpuMs, 1.0 ), framePluginMs, frameFloorMs,
			framePluginMs / frameFloorMs, Pct( threadMs, 0.5 ), Pct( threadMs, 0.95 ), Mean( cpuMs ), Pct( cpuMs, 0.95 ),
			Pct( cpuMs, 1.0 ), frames * instances / ( wallMs / 1000.0 ), loadFrames, loadTotalMs, loadMaxMs, g_loadFootprintPeak, firstFrameMs, reloads, reloadMaxMs,
			scenario, fpStart, fpInit, fpWarm, fpLoaded, fpReloaded,
			fpEnd, fpFreed, ResidentMB(), kVerify * instances, verifyChanged, outMeanMin, g_processFails, FallbackLogs(), FallbackFirstJson().c_str(), glGetError(),
			loopStartFrame, fpLoop, loopRunning.c_str(), LoopStatusJson().c_str(), TwoPassDraws() );
	return 0;
}

// ---------------------------------------------------------------- loadbench (zastoji pri nalaganju)
// Frame-i na 1/fps s (privzeto 60 fps, kot Arena), vsak z glFinish: cas frame-a vkljucuje delo gonilnika in GPU
// (npr. ustvarjanje velike teksture), ki ga Arena placa v istem frame-u. Faze: prvo nalaganje A do
// "ready", 60 mirnih frame-ov, menjava na B do "ready" in se 90 frame-ov (pretapljanje Scene Fade 1 s).
static int LoadBench( const char* bundle, const char* packA, const char* packB, int w, int h, int dynamic, int fps )
{
	if( !CreateContext() || !LoadBundle( bundle ) )
		return 2;
	Plugin pl;
	Target t;
	if( !InitPlugin( pl, w, h ) )
		return 2;
	t.Create( w, h );
	if( dynamic )
	{
		pl.SetF( "FX A Form", (float)lpm::FORM_WAVE );
		for( int g = 0; g < 8; ++g )
			pl.SetF( "G" + std::to_string( g + 1 ) + " FX A", 1.0f );
	}
	for( int i = 0; i < 10; ++i )
		Frame( pl, t, 128.0f );
	glFinish();
	const double fpStart = FootprintMB();
	struct Phase
	{
		double maxMs = 0, fpPeak = 0;
		int frames   = 0;
		std::vector< double > ms;
	};
	auto run = [ & ]( Phase& ph, int extra ) {
		// do "ready" (najvec 2000 frame-ov), nato se extra frame-ov
		int after = -1;
		while( ph.frames < 2000 && ( after < 0 || after < extra ) )
		{
			auto a = Clock::now();
			Frame( pl, t, 128.0f );
			glFinish();
			const double ms = std::chrono::duration< double, std::milli >( Clock::now() - a ).count();
			ph.ms.push_back( ms );
			ph.maxMs  = std::max( ph.maxMs, ms );
			ph.fpPeak = std::max( ph.fpPeak, FootprintMB() );
			++ph.frames;
			if( after >= 0 )
				++after;
			else if( g_ready )
				after = 0;
			usleep( (useconds_t)std::max( 0.0, 1e6 / fps - ms * 1000.0 ) );
		}
		return after >= 0;
	};
	Phase load, idle, sw;
	g_ready = false;
	pl.SetText( "Scene", packA );
	const bool okA = run( load, 0 );
	const double fpLoaded = FootprintMB();
	for( int i = 0; i < 60; ++i )
	{
		auto a = Clock::now();
		Frame( pl, t, 128.0f );
		glFinish();
		const double ms = std::chrono::duration< double, std::milli >( Clock::now() - a ).count();
		idle.ms.push_back( ms );
		idle.maxMs = std::max( idle.maxMs, ms );
		usleep( (useconds_t)std::max( 0.0, 1e6 / fps - ms * 1000.0 ) );
	}
	g_ready = false;
	pl.SetText( "Scene", packB );
	const bool okB = run( sw, 90 );
	glFinish();
	const double fpEnd = FootprintMB();
	printf( "{\"mode\": \"loadbench\", \"width\": %d, \"height\": %d, \"dynamic\": %d, \"fps\": %d, \"ok\": %d, "
			"\"load_frames\": %d, \"load_max_ms\": %.2f, \"load_p50_ms\": %.2f, \"idle_p50_ms\": %.2f, \"idle_max_ms\": %.2f, "
			"\"switch_frames\": %d, \"switch_max_ms\": %.2f, \"switch_p50_ms\": %.2f, "
			"\"fp_start_mb\": %.1f, \"fp_load_peak_mb\": %.1f, \"fp_loaded_mb\": %.1f, \"fp_switch_peak_mb\": %.1f, \"fp_end_mb\": %.1f, "
			"\"process_fails\": %d, \"fallback_logs\": %d, \"fallback_first\": %s, \"glerror\": %u}\n",
			w, h, dynamic, fps, okA && okB ? 1 : 0, load.frames, load.maxMs, Pct( load.ms, 0.5 ), Pct( idle.ms, 0.5 ), idle.maxMs, sw.frames - 90,
			sw.maxMs, Pct( sw.ms, 0.5 ), fpStart, load.fpPeak, fpLoaded, sw.fpPeak, fpEnd, g_processFails, FallbackLogs(),
			FallbackFirstJson().c_str(), glGetError() );
	Call( FF_DEINSTANTIATE_GL, U( 0 ), pl.inst );
	return 0;
}

// ---------------------------------------------------------------- zivljenjski cikel (puscanje)
// N-krat: ustvari instanco, nalozi sceno, izrisi 30 frame-ov, unici. Poraba ne sme rasti.
static int Lifecycle( const char* bundle, const char* lpack, int cycles )
{
	if( !CreateContext() || !LoadBundle( bundle ) )
		return 2;
	Target t;
	t.Create( 1280, 720 );
	std::vector< double > fp;
	for( int c = 0; c < cycles; ++c )
	{
		Plugin pl;
		if( !InitPlugin( pl, 1280, 720 ) )
			return 2;
		int f;
		double m, tot;
		if( !LoadScene( pl, t, lpack, f, m, tot ) )
			return 2;
		for( int i = 0; i < 30; ++i )
			Frame( pl, t, 128.0f );
		Call( FF_DEINSTANTIATE_GL, U( 0 ), pl.inst );
		glFinish();
		fp.push_back( FootprintMB() );
	}
	printf( "{\"mode\": \"lifecycle\", \"cycles\": %d, \"footprint_first_mb\": %.1f, \"footprint_last_mb\": %.1f, \"growth_mb\": %.1f, "
			"\"process_fails\": %d, \"fallback_logs\": %d, \"fallback_first\": %s}\n",
			cycles, fp.front(), fp.back(), fp.back() - fp.front(), g_processFails, FallbackLogs(), FallbackFirstJson().c_str() );
	return 0;
}

// ---------------------------------------------------------------- scenariji iz pregleda kode
// 1. paket s prekrivajocimi se skupinami mora biti zavrnjen (brez prepisa pomnilnika)
// 2. dva klipa iste scene na dveh slojih: zastoj Arene ne sme zamenjati luci med klipoma;
//    ponovno vklopljen sloj ne pokaze looka drugega sloja (samodejnega prevzema ni)
// 4. Fade se konca v koncnem casu (izhod tocno 0 po ~4.6 x Fade)
// 5. pri nizkem fps (3 fps) se fade normalno premika
static std::vector< float > ReadRGB( Target& t )
{
	std::vector< float > px( (size_t)t.w * t.h * 4 ), rgb( (size_t)t.w * t.h * 3 );
	glBindFramebuffer( GL_FRAMEBUFFER, t.fbo );
	glReadPixels( 0, 0, t.w, t.h, GL_RGBA, GL_FLOAT, px.data() );
	glBindFramebuffer( GL_FRAMEBUFFER, 0 );
	for( size_t i = 0; i < (size_t)t.w * t.h; ++i )
		for( int c = 0; c < 3; ++c )
			rgb[ i * 3 + c ] = px[ i * 4 + c ];
	return rgb;
}
static double MaxDiff( const std::vector< float >& a, const std::vector< float >& b )
{
	double m = 0;
	for( size_t i = 0; i < a.size(); ++i )
		m = std::max( m, (double)std::fabs( a[ i ] - b[ i ] ) );
	return m;
}
static double MaxVal( const std::vector< float >& a )
{
	double m = 0;
	for( float v : a )
		m = std::max( m, (double)v );
	return m;
}
static double MeanVal( const std::vector< float >& a )
{
	double m = 0;
	for( float v : a )
		m += v;
	return a.empty() ? 0.0 : m / (double)a.size();
}
// ---- uporabniski vmesnik v Areni: prikazna imena, vidnost in besedilo vrednosti
static std::string DisplayName( Plugin& pl, const std::string& n )
{
	char buf[ 64 ] = { 0 };
	GetStringStruct s;
	s.parameterNumber         = (FFUInt32)pl.Find( n );
	s.stringBuffer.address    = buf;
	s.stringBuffer.maxToWrite = sizeof( buf ) - 1;
	Call( FF_GET_PARAM_DISPLAY_NAME, P( &s ), pl.inst );
	return buf;
}
static bool Visible( Plugin& pl, const std::string& n )
{
	return Call( FF_GET_PRAMETER_VISIBILITY, U( (FFUInt32)pl.Find( n ) ), pl.inst ).UIntValue != 0;
}
static std::string DisplayValue( Plugin& pl, const std::string& n )
{
	const char* s = (const char*)Call( FF_GET_PARAMETER_DISPLAY, U( (FFUInt32)pl.Find( n ) ), pl.inst ).PointerValue;
	return s ? std::string( s ) : std::string();
}

// Vrne stevilo napak; vsako izpise na stderr. Pricakuje nalozeno temple.lpack (5 skupin) in Fade 0.3.
static int CheckUi( Plugin& pl, Target& t )
{
	int fails   = 0;
	auto expect = [ & ]( bool ok, const std::string& what ) {
		if( !ok )
		{
			fprintf( stderr, "FAIL ui: %s\n", what.c_str() );
			++fails;
		}
	};
	auto name = [ & ]( const std::string& n, const std::string& want ) {
		const std::string got = DisplayName( pl, n );
		expect( got == want, n + " display name '" + got + "' != '" + want + "'" );
	};
	auto text = [ & ]( const std::string& n, const std::string& want ) {
		const std::string got = DisplayValue( pl, n );
		expect( got == want, n + " value text '" + got + "' != '" + want + "'" );
	};
	name( "G1 Dimmer", "Column LEDs" );
	name( "G1 Color", "Color" );
	name( "G1 Color Alpha", "Color" );
	name( "G2 FX A", "Statue" );
	name( "G3 FX B", "Back Windows" );
	name( "G4 Col FX", "Ceiling Battens" );
	name( "G5 Flash", "Ambient" );
	for( const char* n : { "G5 Dimmer", "G5 Color", "G5 FX A", "G5 Flash", "Color A", "Color B Blue", "All Color", "All Color Mix", "Scene Fade", "Loop" } )
		expect( Visible( pl, n ), std::string( n ) + " should be visible" );
	for( const char* n : { "G6 Dimmer", "G6 Color", "G6 Color Sat", "G6 FX A", "G8 FX B", "G6 Col FX", "G8 Flash", "FX A Spare 1",
						   "Col Spare 2", "Flash Spare 1" } )
		expect( !Visible( pl, n ), std::string( n ) + " should be hidden" );
	text( "Master", "100%" );
	text( "G1 Dimmer", "100%" );
	text( "FX B Width", "50%" );
	text( "FX A Phase", "360 deg" );
	text( "Exposure", "+0.0 EV" );
	text( "Fade", "0.30 s" );
	text( "Scene Fade", "1.0 s" );
	text( "All Color Mix", "0%" );
	text( "Color B Blue", "255" );
	text( "Color A Green", "0" );
	// Color A in B samo pri paleti A-B (skrivanje po nacinu)
	pl.SetF( "Col Palette", 2.0f );
	Frame( pl, t, 128.0f );
	expect( !Visible( pl, "Color A" ) && !Visible( pl, "Color B Blue" ), "Color A/B should hide for palette Fire" );
	pl.SetF( "Col Palette", 0.0f );
	Frame( pl, t, 128.0f );
	expect( Visible( pl, "Color A Green" ) && Visible( pl, "Color B" ), "Color A/B should show again for palette A-B" );
	return fails;
}

static int Scenarios( const char* bundle, const char* lpack, const char* badLpack )
{
	if( !CreateContext() || !LoadBundle( bundle ) )
		return 2;
	const int W = 640, H = 360;

	// 1. prekrivajoce se skupine
	Plugin D;
	Target td;
	if( !InitPlugin( D, W, H ) )
		return 2;
	td.Create( W, H );
	g_logs.clear();
	D.SetText( "Scene", badLpack );
	for( int i = 0; i < 20; ++i )
		Frame( D, td, 128.0f );
	bool overlapRejected = false;
	for( auto& l : g_logs )
		overlapRejected |= l.find( "groups overlap" ) != std::string::npos;
	Call( FF_DEINSTANTIATE_GL, U( 0 ), D.inst );

	// dva klipa (sloja) iste scene: A = stebri rdeci, B = stebri modri
	Plugin A, B;
	Target ta, tb;
	if( !InitPlugin( A, W, H ) || !InitPlugin( B, W, H ) )
		return 2;
	ta.Create( W, H );
	tb.Create( W, H );
	int f;
	double m, tot;
	if( !LoadScene( A, ta, lpack, f, m, tot ) || !LoadScene( B, tb, lpack, f, m, tot ) )
		return 2;
	for( Plugin* pl : { &A, &B } )
	{
		pl->SetF( "Dither", 0.0f );
		pl->SetF( "Fade", 0.3f );
		pl->SetF( "G1 Color Sat", 1.0f );
	}
	const int uiFails = CheckUi( A, ta );
	A.SetF( "G1 Color", 0.0f );
	B.SetF( "G1 Color", 0.66f );
	auto both = [ & ]( int frames ) {
		for( int i = 0; i < frames; ++i )
		{
			Frame( A, ta, 128.0f );
			Frame( B, tb, 128.0f );
			usleep( 16000 );
		}
	};
	both( 110 );
	const std::vector< float > a0 = ReadRGB( ta );
	const std::vector< float > b0 = ReadRGB( tb );

	// 2a. zastoj Arene 0.35 s: noben klip ne sme prevzeti luci drugega (preverimo oba)
	usleep( 350000 );
	Frame( A, ta, 128.0f );
	Frame( B, tb, 128.0f );
	const double stallJump = std::max( MaxDiff( a0, ReadRGB( ta ) ), MaxDiff( b0, ReadRGB( tb ) ) );

	// 2b. B izklopljen 1 s (bypass naglasnega sloja), A tece; ob vklopu B pokaze SVOJ look
	//     (instanca ohrani stanje), nikoli looka A (samodejnega prevzema ni)
	for( int i = 0; i < 60; ++i )
	{
		Frame( A, ta, 128.0f );
		usleep( 16000 );
	}
	Frame( A, ta, 128.0f );
	Frame( B, tb, 128.0f );
	const double restartForeign = MaxDiff( ReadRGB( tb ), b0 );// prvi frame po vklopu = lastni look
	both( 120 );
	const double returnDiff = MaxDiff( ReadRGB( tb ), b0 );

	// 4. Fade 0.2 s do nic: po 1.3 s mora biti izhod tocno 0 (ne eksponentni rep)
	A.SetF( "Fade", 0.2f );
	A.SetF( "Master", 0.0f );
	for( int i = 0; i < 80; ++i )
	{
		Frame( A, ta, 128.0f );
		usleep( 16000 );
	}
	const double fadeResidual = MaxVal( ReadRGB( ta ) );

	// 5. nizek fps (3 fps, Arena pod veliko obremenitvijo): fade se mora se vedno premikati.
	// B najprej nekaj casa rise sam pri normalni hitrosti, nato ugasne pri 3 fps.
	for( int i = 0; i < 110; ++i )
	{
		Frame( B, tb, 128.0f );
		usleep( 16000 );
	}
	B.SetF( "Fade", 1.0f );
	B.SetF( "Master", 0.0f );
	std::vector< double > lowFps;
	for( int i = 0; i < 4; ++i )
	{
		usleep( 330000 );
		Frame( B, tb, 128.0f );
		lowFps.push_back( MeanVal( ReadRGB( tb ) ) );// povprecje: HDR cevi ostanejo odrezane na 1.0
	}
	const double lowFpsProgress = lowFps.front() - lowFps.back();

	Call( FF_DEINSTANTIATE_GL, U( 0 ), A.inst );
	Call( FF_DEINSTANTIATE_GL, U( 0 ), B.inst );

	// 6. barve: E uporablja nove kontrole, F isto barvo po starem (barva skupine). Sliki morata biti enaki.
	Plugin E, F;
	Target te, tf;
	if( !InitPlugin( E, W, H ) || !InitPlugin( F, W, H ) )
		return 2;
	te.Create( W, H );
	tf.Create( W, H );
	if( !LoadScene( E, te, lpack, f, m, tot ) || !LoadScene( F, tf, lpack, f, m, tot ) )
		return 2;
	auto settle = [ & ]() {
		for( int i = 0; i < 4; ++i )
		{
			Frame( E, te, 128.0f );
			Frame( F, tf, 128.0f );
		}
	};
	for( Plugin* pl : { &E, &F } )
		pl->SetF( "Dither", 0.0f );
	// 6a. All Color rdeca, Mix 100 %  ==  vse skupine rdece
	E.SetF( "All Color", 1.0f );
	E.SetF( "All Color Green", 0.0f );
	E.SetF( "All Color Blue", 0.0f );
	E.SetF( "All Color Mix", 100.0f );
	for( int g = 1; g <= 5; ++g )
	{
		F.SetF( "G" + std::to_string( g ) + " Color", 0.0f );
		F.SetF( "G" + std::to_string( g ) + " Color Sat", 1.0f );
	}
	settle();
	const double allColorDiff = MaxDiff( ReadRGB( te ), ReadRGB( tf ) );
	// 6b. All Color Mix 50 %: slika mora biti med obema (ne enaka nobeni)
	E.SetF( "All Color Mix", 50.0f );
	for( int g = 1; g <= 5; ++g )
		F.SetF( "G" + std::to_string( g ) + " Color Sat", 0.0f );
	settle();
	const double allHalfFromWhite = MaxDiff( ReadRGB( te ), ReadRGB( tf ) );
	// 6c. paleta A-B, Static, Phase 0: G1 v barvnem FX dobi tocno Color A (zelena)
	E.SetF( "All Color Mix", 0.0f );
	E.SetF( "Col Palette", 0.0f );
	E.SetF( "Col Mode", (float)lpm::COL_STATIC );
	E.SetF( "Col Phase", 0.0f );
	E.SetF( "G1 Col FX", 1.0f );
	E.SetF( "Color A", 0.0f );
	E.SetF( "Color A Green", 1.0f );
	E.SetF( "Color A Blue", 0.0f );
	F.SetF( "G1 Color", 1.0f / 3.0f );
	F.SetF( "G1 Color Sat", 1.0f );
	settle();
	const double chaseADiff = MaxDiff( ReadRGB( te ), ReadRGB( tf ) );
	// 6d. Col Phase 360: druga fikstura G1 dobi Color B, zato slika ni vec enaka
	E.SetF( "Col Phase", 360.0f );
	settle();
	const double chaseBMoved = MaxDiff( ReadRGB( te ), ReadRGB( tf ) );
	// 6e. Bri skupine velja tudi za paleto A-B (G1 Bri 0.3 mora potemniti G1)
	E.SetF( "Col Phase", 0.0f );
	settle();
	const double abFull = MeanVal( ReadRGB( te ) );
	E.SetF( "G1 Color Bri", 0.3f );
	settle();
	const double abDimmed = abFull - MeanVal( ReadRGB( te ) );
	Call( FF_DEINSTANTIATE_GL, U( 0 ), E.inst );
	Call( FF_DEINSTANTIATE_GL, U( 0 ), F.inst );

	// 7. menjava scene (isto prizorisce, drugo ozadje): nikoli crnina, nivoji ostanejo
	char real[ PATH_MAX ];
	if( !realpath( lpack, real ) )
		return 2;
	std::string dir = badLpack;
	dir             = dir.substr( 0, dir.find_last_of( '/' ) );
	const std::string sw = dir + "/switch.lpack", late = dir + "/late.lpack", huge = dir + "/huge.lpack";
	unlink( sw.c_str() );
	unlink( late.c_str() );
	if( symlink( real, sw.c_str() ) != 0 )
		return 2;
	Plugin S;
	Target ts;
	if( !InitPlugin( S, W, H ) )
		return 2;
	ts.Create( W, H );
	if( !LoadScene( S, ts, lpack, f, m, tot ) )
		return 2;
	S.SetF( "Dither", 0.0f );
	S.SetF( "Fade", 0.5f );
	S.SetF( "G2 Dimmer", 40.0f );
	for( int i = 0; i < 180; ++i )// Fade 0.5 s tece v realnem casu: ustalimo (~2.9 s > 4.6 x Fade)
	{
		Frame( S, ts, 128.0f );
		usleep( 16000 );
	}
	const std::vector< float > sref = ReadRGB( ts );
	auto readyLogs = [ & ]() {
		int n = 0;
		for( auto& l : g_logs )
			n += l.find( ": ready " ) != std::string::npos ? 1 : 0;
		return n;
	};
	auto runFor = [ & ]( int frames ) {
		double worst = 0.0;
		for( int i = 0; i < frames; ++i )
		{
			Frame( S, ts, 128.0f );
			worst = std::max( worst, MaxDiff( ReadRGB( ts ), sref ) );
		}
		return worst;
	};
	g_logs.clear();
	S.SetText( "Scene", sw.c_str() );
	const double switchWorst = runFor( 40 );
	const int switchReady    = readyLogs();
	// neuspelo nalaganje: trenutna scena ostane
	g_logs.clear();
	S.SetText( "Scene", late.c_str() );
	const double failWorst = runFor( 10 );
	bool keptLog           = false;
	for( auto& l : g_logs )
		keptLog |= l.find( "keeping the current scene" ) != std::string::npos;
	// ista pot znova, ko datoteka obstaja (disk priklopljen kasneje)
	if( symlink( real, late.c_str() ) != 0 )
		return 2;
	g_logs.clear();
	S.SetText( "Scene", late.c_str() );
	runFor( 40 );
	const int retryReady = readyLogs();
	// ista pot brez spremembe: nic
	g_logs.clear();
	S.SetText( "Scene", late.c_str() );
	runFor( 10 );
	const int sameReady = readyLogs();
	// nov izvoz na isto pot (drug cas spremembe): nalozi znova
	struct stat st0;
	stat( real, &st0 );
	struct timeval tv[ 2 ] = { { st0.st_atimespec.tv_sec, 0 }, { st0.st_mtimespec.tv_sec + 5, 0 } };
	utimes( real, tv );
	g_logs.clear();
	S.SetText( "Scene", late.c_str() );
	const double reexportWorst = runFor( 40 );
	const int reexportReady    = readyLogs();
	tv[ 1 ].tv_sec = st0.st_mtimespec.tv_sec;
	tv[ 1 ].tv_usec = (int)( st0.st_mtimespec.tv_nsec / 1000 );
	utimes( real, tv );
	// prevelik paket (8192 x 8192 x 64 = 16 GiB) se zavrne, preden karkoli alocira
	{
		FILE* hf = fopen( huge.c_str(), "wb" );
		std::string hdr = "LPK1\nwidth 8192\nheight 8192\nformat rgb9e5\ndata_offset 4096\nlayer_bytes 268435456\n";
		for( int l = 0; l < 64; ++l )
			hdr += "layer L" + std::to_string( l ) + "\n";
		hdr += "end\n";
		hdr.resize( 4096, ' ' );
		fwrite( hdr.data(), 1, hdr.size(), hf );
		fclose( hf );
	}
	g_logs.clear();
	S.SetText( "Scene", huge.c_str() );
	runFor( 3 );
	bool tooLarge = false;
	for( auto& l : g_logs )
		tooLarge |= l.find( "scene too large" ) != std::string::npos;
	auto logHas = [ & ]( const char* what ) {
		bool found = false;
		for( auto& l : g_logs )
			found |= l.find( what ) != std::string::npos;
		return found;
	};
	// pokvarjen data_offset (SIZE_MAX): brez preliva, zavrnjen kot skrajsana datoteka
	const std::string badOff = dir + "/badoffset.lpack";
	{
		FILE* src = fopen( real, "rb" );
		std::string head( 4096, ' ' );
		const size_t got = src ? fread( &head[ 0 ], 1, head.size(), src ) : 0;
		if( src )
			fclose( src );
		const size_t at = head.find( "data_offset " );
		if( got != head.size() || at == std::string::npos )
			return 2;
		head.replace( at, head.find( '\n', at ) - at, "data_offset 18446744073709551615" );
		head.resize( 4096, ' ' );
		FILE* bf = fopen( badOff.c_str(), "wb" );
		if( !bf )
			return 2;
		fwrite( head.data(), 1, head.size(), bf );
		fclose( bf );
		if( truncate( badOff.c_str(), st0.st_size ) != 0 )
			return 2;
	}
	g_logs.clear();
	S.SetText( "Scene", badOff.c_str() );
	const double badOffWorst = runFor( 3 );
	const bool badOffRejected = logHas( "file is truncated" );
	// datoteka se med nalaganjem skrajsa (kot odklopljen disk): napaka nalaganja, ne sesutje; slika ostane
	const std::string shrink = dir + "/shrink.lpack";
	if( copyfile( real, shrink.c_str(), nullptr, COPYFILE_DATA ) != 0 )
		return 2;
	g_logs.clear();
	S.SetText( "Scene", shrink.c_str() );
	Frame( S, ts, 128.0f );// zacne nalaganje (najvec 2 sloja vnaprej)
	if( truncate( shrink.c_str(), st0.st_size / 2 ) != 0 )
		return 2;
	double shrinkWorst = 0.0;
	for( int i = 0; i < 80; ++i )
	{
		Frame( S, ts, 128.0f );
		shrinkWorst = std::max( shrinkWorst, MaxDiff( ReadRGB( ts ), sref ) );
		usleep( 2000 );
	}
	const bool readError = logHas( "read error (keeping the current scene)" );
	const int shrinkReady = readyLogs();
	// pretapljanje (Scene Fade 1 s): v crno sceno z enako postavitvijo (glava prave scene, podatki nicle)
	const std::string black = dir + "/black.lpack";
	{
		std::vector< char > head( 4096 );
		FILE* src        = fopen( real, "rb" );
		const size_t got = src ? fread( head.data(), 1, head.size(), src ) : 0;
		if( src )
			fclose( src );
		FILE* bf = fopen( black.c_str(), "wb" );
		if( !bf )
			return 2;
		fwrite( head.data(), 1, got, bf );
		fclose( bf );
		if( truncate( black.c_str(), st0.st_size ) != 0 )
			return 2;
	}
	auto waitReady = [ & ]() {
		for( int i = 0; i < 400 && readyLogs() == 0; ++i )
		{
			Frame( S, ts, 128.0f );
			usleep( 2000 );
		}
		return readyLogs();
	};
	auto realTime = [ & ]( int frames ) {
		for( int i = 0; i < frames; ++i )
		{
			Frame( S, ts, 128.0f );
			usleep( 16000 );
		}
	};
	S.SetF( "Scene Fade", 1.0f );
	g_logs.clear();
	S.SetText( "Scene", black.c_str() );
	const int blackReady = waitReady();
	realTime( 30 );// priblizno pol pretapljanja
	const double midRatio = MeanVal( ReadRGB( ts ) ) / std::max( MeanVal( sref ), 1e-6 );
	realTime( 60 );
	const double endMean = MeanVal( ReadRGB( ts ) );
	// Scene Fade 0 = rez: takoj nazaj na isto sliko (enaka postavitev, nivoji ostanejo)
	S.SetF( "Scene Fade", 0.0f );
	g_logs.clear();
	S.SetText( "Scene", sw.c_str() );
	const int cutReady   = waitReady();
	const double cutDiff = MaxDiff( ReadRGB( ts ), sref );
	// 8. nalaganje brez napredka (zataknjen disk): testna kljuca plugina zadrzita sloje in dasta lazno
	//    uro (0.5 s na frame), zato test ne caka 10 s. Pricakujemo: noben log, dokler napredek prihaja
	//    (sloj vsakih 5 s), natanko en log ob zastoju in nov log ob novem nalaganju.
	int stallFails = 0;
	{
		auto holdLoad = (void ( * )( int ))dlsym( g_bundle, "LpmTestHoldLoad" );
		auto setClock = (void ( * )( double ))dlsym( g_bundle, "LpmTestSetPumpClock" );
		const std::string st1 = dir + "/stall1.lpack", st2 = dir + "/stall2.lpack", st3 = dir + "/stall3.lpack";
		for( const std::string& p : { st1, st2, st3 } )
		{
			unlink( p.c_str() );
			if( symlink( real, p.c_str() ) != 0 )
				return 2;
		}
		if( !holdLoad || !setClock )
			stallFails = 100;
		else
		{
			const char* kStall = "made no progress for 10 s";
			double clk         = 1000.0;
			auto stallFrames   = [ & ]( int frames ) {
				for( int i = 0; i < frames; ++i )
				{
					setClock( clk );
					Frame( S, ts, 128.0f );
					clk += 0.5;
					usleep( 2000 );// cas za delovno nit (sloj mora biti prebran)
				}
			};
			// a) napredek vsakih 5 s (10 frame-ov): nikoli 10 s brez novega sloja
			g_logs.clear();
			holdLoad( 0 );
			S.SetText( "Scene", st1.c_str() );
			for( int k = 1; k <= 14; ++k )
			{
				holdLoad( k );
				stallFrames( 10 );
			}
			stallFrames( 10 );
			const int progressLines = LogCount( kStall ), progressReady = readyLogs();
			// b) nova scena se ne premakne: natanko en log (tudi po nadaljnjih 20 s)
			g_logs.clear();
			holdLoad( 0 );
			S.SetText( "Scene", st2.c_str() );
			stallFrames( 30 );
			const int stallLines = LogCount( kStall );
			stallFrames( 40 );
			const int stallLinesLater = LogCount( kStall );
			const int keptLines       = LogCount( "made no progress for 10 s (0 of 14 passes on the GPU), keeping the current scene" );
			// c) novo nalaganje (druga pot) med zastojem: nov log
			g_logs.clear();
			S.SetText( "Scene", st3.c_str() );
			stallFrames( 30 );
			const int freshLines = LogCount( kStall );
			holdLoad( -1 );
			setClock( -1.0 );
			waitReady();
			stallFails = ( progressLines != 0 ) + ( progressReady != 1 ) + ( stallLines != 1 ) + ( stallLinesLater != 1 ) + ( keptLines != 1 ) + ( freshLines != 1 );
			if( stallFails )
				fprintf( stderr, "load stall: progress lines %d ready %d, stall lines %d later %d kept %d, fresh %d\n", progressLines, progressReady,
						 stallLines, stallLinesLater, keptLines, freshLines );
		}
		for( const std::string& p : { st1, st2, st3 } )
			unlink( p.c_str() );
	}
	const int fadeFails  = ( blackReady != 1 ) + !( midRatio > 0.15 && midRatio < 0.92 ) + ( endMean > 0.002 ) + ( cutReady != 1 ) + ( cutDiff > 0.01 );
	if( fadeFails )
		fprintf( stderr, "scene fade: ready %d, mid ratio %.3f, end mean %.4f, cut ready %d diff %.4f\n", blackReady, midRatio, endMean, cutReady, cutDiff );
	Call( FF_DEINSTANTIATE_GL, U( 0 ), S.inst );
	unlink( sw.c_str() );
	unlink( late.c_str() );
	unlink( huge.c_str() );
	unlink( black.c_str() );
	unlink( badOff.c_str() );
	unlink( shrink.c_str() );
	const int sceneFails = ( switchWorst > 0.01 ) + ( switchReady != 1 ) + ( failWorst > 0.01 ) + !keptLog + ( retryReady != 1 ) + ( sameReady != 0 ) +
						   ( reexportReady != 1 ) + ( reexportWorst > 0.01 ) + !tooLarge + !badOffRejected + ( badOffWorst > 0.01 ) + !readError +
						   ( shrinkWorst > 0.01 ) + ( shrinkReady != 0 );
	if( sceneFails )
		fprintf( stderr, "scene switch: worst %.4f ready %d, fail worst %.4f kept %d, retry %d, same %d, reexport %d worst %.4f, too large %d, "
				 "bad offset %d worst %.4f, read error %d worst %.4f ready %d\n",
				 switchWorst, switchReady, failWorst, keptLog ? 1 : 0, retryReady, sameReady, reexportReady, reexportWorst, tooLarge ? 1 : 0,
				 badOffRejected ? 1 : 0, badOffWorst, readError ? 1 : 0, shrinkWorst, shrinkReady );
	printf( "{\"overlap_rejected\": %d, \"stall_jump\": %.5f, \"restart_diff_own\": %.5f, \"return_diff\": %.5f, "
			"\"fade_residual\": %.7f, \"low_fps_progress\": %.4f, \"ui_fails\": %d, \"all_color_diff\": %.5f, \"all_half_from_white\": %.5f, \"chase_a_diff\": %.5f, \"chase_b_moved\": %.5f, \"ab_bri_dims\": %.5f, \"scene_switch_fails\": %d, \"scene_fade_fails\": %d, \"load_stall_fails\": %d, \"process_fails\": %d, \"glerror\": %u}\n",
			overlapRejected ? 1 : 0, stallJump, restartForeign, returnDiff, fadeResidual, lowFpsProgress, uiFails, allColorDiff, allHalfFromWhite, chaseADiff, chaseBMoved, abDimmed, sceneFails, fadeFails, stallFails, g_processFails, glGetError() );
	return 0;
}

// ---------------------------------------------------------------- dvoprehodno mesanje
// 1. Ne tece, ko je kompozicija velika kot paket (720p v 720p).
// 2. 720p paket v 4K kompoziciji (14 prizganih passov): tece pri neposrednem izrisu in predpomnilniku,
//    razlika do enoprehodnega je pod 1 LSB 8-bitnega izhoda, vmesna tekstura je ena (RGBA32F) za dve instanci.
// 3. Ne tece, ko stanje hosta spremeni 1. prehod (blend, scissor, maska barv): slika je enoprehodna.
//    Preskoci se z "nohoststate": debug bundle (FFGL_DEBUG) ob takem stanju hosta sprozi assert SDK.
// 4. Viewport hosta z zamikom in manjsi od viewporta FFGL: tece, 2. prehod gre v isti viewport kot enoprehodni
//    izris (zunaj ostane vsebina cilja).
// 5. Scene Fade (stara scena se pristeje v 1. prehodu): tece, slika enaka enoprehodni.
// 6. Ne tece z enim samim prizganim passom; po 2 s brez rabe in z instancami gre tekstura iz VRAM.
static void FillTarget( Target& t, float r, float g, float b )
{
	glBindFramebuffer( GL_FRAMEBUFFER, t.fbo );
	glViewport( 0, 0, t.w, t.h );
	glClearColor( r, g, b, 1.0f );
	glClear( GL_COLOR_BUFFER_BIT );
	glClearColor( 0.0f, 0.0f, 0.0f, 0.0f );
	glBindFramebuffer( GL_FRAMEBUFFER, 0 );
}

// Frame z viewportom hosta (x, y, w, h), ki ni ves cilj
static void FrameViewport( Plugin& pl, Target& t, int x, int y, int w, int h )
{
	glBindFramebuffer( GL_FRAMEBUFFER, t.fbo );
	glViewport( x, y, w, h );
	SetBeatinfoStruct bi;
	bi.bpm      = 128.0f;
	double bars = g_simTime * 128.0 / 60.0 / 4.0;
	bi.barPhase = (float)( bars - std::floor( bars ) );
	Call( FF_SET_BEATINFO, P( &bi ), pl.inst );
	ProcessOpenGLStruct pgl = { 0, nullptr, t.fbo };
	if( Call( FF_PROCESS_OPENGL, P( &pgl ), pl.inst ).UIntValue != FF_SUCCESS )
		++g_processFails;
	glBindFramebuffer( GL_FRAMEBUFFER, 0 );
	g_simTime += 1.0 / 60.0;
}

// lpackB: ista vsebina na drugi poti (npr. trda povezava), da Scene Fade res zamenja sceno
static int TwoPass( const char* bundle, const char* lpack, const char* lpackB, bool hostState )
{
	if( !CreateContext() || !LoadBundle( bundle ) )
		return 2;
	auto setMode  = (void ( * )( int ))dlsym( g_bundle, "LpmTestSetTwoPass" );
	auto counters = (void ( * )( long long*, long long* ))dlsym( g_bundle, "LpmTestTwoPassCounters" );
	if( !setMode || !counters )
	{
		fprintf( stderr, "twopass: test hooks missing\n" );
		return 2;
	}
	long long twoPass = 0, mixBytes = 0;
	auto snap  = [ & ]() { counters( &twoPass, &mixBytes ); };
	int fails  = 0;
	auto expect = [ & ]( bool ok, const char* what ) {
		if( !ok )
		{
			++fails;
			fprintf( stderr, "twopass FAIL: %s\n", what );
		}
	};
	const long long mixOne = (long long)1280 * 720 * 16;// ena vmesna tekstura RGBA32F za 720p paket
	int f;
	double m, tot;

	// ---- 1. kompozicija = paket: enoprehodno
	{
		Plugin pl;
		Target t;
		if( !InitPlugin( pl, 1280, 720 ) )
			return 2;
		t.Create( 1280, 720 );
		if( !LoadScene( pl, t, lpack, f, m, tot ) )
			return 2;
		snap();
		const long long tp0 = twoPass;
		for( int i = 0; i < 6; ++i )
		{
			pl.SetF( "Master", i < 4 ? 50.0f + i : 60.0f );// 4 neposredni izrisi, nato miren look
			Frame( pl, t, 128.0f );
		}
		snap();
		expect( twoPass == tp0 && mixBytes == 0, "taken although the comp is the pack size" );
		Call( FF_DEINSTANTIATE_GL, U( 0 ), pl.inst );
	}

	// ---- 2. 720p paket v 4K kompoziciji, dve instanci
	const int BW = 3840, BH = 2160;
	Plugin q, q2;
	Target tq;
	if( !InitPlugin( q, BW, BH ) || !InitPlugin( q2, BW, BH ) )
		return 2;
	tq.Create( BW, BH );
	setMode( 0 );// enoprehodno (referenca), tudi med nalaganjem
	if( !LoadScene( q, tq, lpack, f, m, tot ) || !LoadScene( q2, tq, lpack, f, m, tot ) )
		return 2;
	auto drawQ = [ & ]( Plugin& p, float master ) {
		p.SetF( "Master", master );
		Frame( p, tq, 128.0f );
	};
	drawQ( q, 60.0f );
	drawQ( q, 50.0f );
	const std::vector< float > single = ReadRGB( tq );
	drawQ( q, 50.0f );// prvi miren frame: predpomnilnik (RGB10_A2), referenca za predpomnjeno dvoprehodno sliko
	const std::vector< float > singleCache = ReadRGB( tq );
	snap();
	expect( mixBytes == 0, "buffer allocated while the path is off" );
	setMode( -1 );
	drawQ( q, 60.0f );
	snap();
	const long long tq0 = twoPass;
	drawQ( q, 50.0f );
	const std::vector< float > two = ReadRGB( tq );
	drawQ( q, 50.0f );// prvi miren frame: predpomnilnik se zmesa dvoprehodno
	const std::vector< float > twoCache = ReadRGB( tq );
	snap();
	double twoDiff = std::max( MaxDiff( two, single ), MaxDiff( twoCache, singleCache ) );
	expect( twoPass - tq0 == 2, "not taken at 4K with a 720p pack (direct and cache)" );
	expect( twoDiff <= 1.0 / 255.0, "differs from one pass by more than 1 LSB of 8 bits" );
	expect( mixBytes == mixOne, "buffer size is not one RGBA32F pack" );
	drawQ( q2, 60.0f );
	snap();
	expect( mixBytes == mixOne, "second instance in the same context did not share the buffer" );

	// ---- 3. stanje hosta, ki bi spremenilo 1. prehod: enoprehodno
	double blendErr = 0.0;
	if( hostState )
	{
		// blend: slika = enoprehodni izris + siva vsebina cilja
		drawQ( q, 70.0f );
		snap();
		long long tq1 = twoPass;
		FillTarget( tq, 0.25f, 0.25f, 0.25f );
		glEnable( GL_BLEND );
		glBlendFunc( GL_ONE, GL_ONE );
		drawQ( q, 50.0f );
		glDisable( GL_BLEND );
		glBlendFunc( GL_ONE, GL_ZERO );
		const std::vector< float > blended = ReadRGB( tq );
		snap();
		for( size_t i = 0; i < blended.size(); ++i )
			blendErr = std::max( blendErr, (double)std::fabs( blended[ i ] - ( single[ i ] + 0.25f ) ) );
		expect( twoPass == tq1, "taken with blend enabled by the host" );
		expect( blendErr < 2e-3, "blended frame differs from one pass + target contents" );
		// scissor (box cez ves cilj) in maska barv (alfa izklopljena): slika RGB enaka enoprehodni
		for( int k = 0; k < 2; ++k )
		{
			drawQ( q, 70.0f );
			snap();
			tq1 = twoPass;
			if( k == 0 )
			{
				glEnable( GL_SCISSOR_TEST );
				glScissor( 0, 0, BW, BH );
			}
			else
				glColorMask( GL_TRUE, GL_TRUE, GL_TRUE, GL_FALSE );
			drawQ( q, 50.0f );
			glDisable( GL_SCISSOR_TEST );
			glColorMask( GL_TRUE, GL_TRUE, GL_TRUE, GL_TRUE );
			const std::vector< float > px = ReadRGB( tq );
			snap();
			expect( twoPass == tq1, k == 0 ? "taken with the host scissor test enabled" : "taken with a host colour mask" );
			expect( MaxDiff( px, single ) == 0.0, k == 0 ? "scissor frame differs from one pass" : "colour-mask frame differs from one pass" );
		}
	}

	// ---- 4. viewport hosta z zamikom in manjsi: dvoprehodno v isti viewport, zunaj ostane magenta
	{
		const int vx = 160, vy = 90, vw = BW - 640, vh = BH - 360;
		auto drawVp = [ & ]( float master ) {
			FillTarget( tq, 1, 0, 1 );
			q.SetF( "Master", master );
			FrameViewport( q, tq, vx, vy, vw, vh );
			return ReadRGB( tq );
		};
		setMode( 0 );
		drawVp( 70.0f );
		const std::vector< float > ref = drawVp( 50.0f );
		setMode( -1 );
		drawVp( 70.0f );
		snap();
		const long long tq3 = twoPass;
		const std::vector< float > px = drawVp( 50.0f );
		snap();
		int outsideBad = 0;
		for( int y = 0; y < BH; ++y )
			for( int x = 0; x < BW; ++x )
				if( x < vx || x >= vx + vw || y < vy || y >= vy + vh )
				{
					const float* c = &px[ ( (size_t)y * BW + x ) * 3 ];
					outsideBad += ( c[ 0 ] != 1.0f || c[ 1 ] != 0.0f || c[ 2 ] != 1.0f ) ? 1 : 0;
				}
		expect( twoPass - tq3 == 1, "not taken with an offset, smaller host viewport" );
		expect( outsideBad == 0, "offset viewport: pixels outside the host viewport changed" );
		twoDiff = std::max( twoDiff, MaxDiff( px, ref ) );
		expect( MaxDiff( px, ref ) <= 1.0 / 255.0, "offset viewport: differs from one pass by more than 1 LSB" );
	}

	// ---- 5. Scene Fade 10 s na isto vsebino z druge poti: stara scena v 1. prehodu, slika = enoprehodna
	if( lpackB )
	{
		q.SetF( "Scene Fade", 10.0f );
		g_ready = false;
		q.SetText( "Scene", lpackB );
		for( int i = 0; i < 2000 && !g_ready; ++i )
		{
			drawQ( q, 50.0f + ( i & 1 ) );
			usleep( 1000 );
		}
		expect( g_ready, "scene fade: second scene did not load" );
		// zaporedna frame-a (pretapljanje napreduje za ~1 ms od 10 s): dvoprehodno, nato enoprehodno
		snap();
		const long long tq4 = twoPass;
		drawQ( q, 50.0f );
		const std::vector< float > fadeTwo = ReadRGB( tq );
		snap();
		setMode( 0 );
		drawQ( q, 51.0f );
		drawQ( q, 50.0f );
		const std::vector< float > fadeOne = ReadRGB( tq );
		setMode( -1 );
		expect( twoPass - tq4 == 1, "not taken during a Scene Fade between packs of the same size" );
		twoDiff = std::max( twoDiff, MaxDiff( fadeTwo, fadeOne ) );
		expect( MaxDiff( fadeTwo, fadeOne ) <= 1.0 / 255.0, "scene fade: differs from one pass by more than 1 LSB" );
		q.SetF( "Scene Fade", 0.0f );
	}

	// ---- 6. premalo prizganih passov (samo kip): enoprehodno; po 2 s brez rabe gre tekstura iz VRAM
	snap();
	const long long tq2 = twoPass;
	for( int g = 0; g < 8; ++g )
		q.SetF( "G" + std::to_string( g + 1 ) + " Dimmer", g == 1 ? 100.0f : 0.0f );
	drawQ( q, 40.0f );
	drawQ( q, 30.0f );
	snap();
	expect( twoPass == tq2, "taken with a single lit pass" );
	// druga instanca: miren look (prvi miren frame se zmesa dvoprehodno, nato samo kopija predpomnilnika)
	drawQ( q2, 60.0f );
	drawQ( q2, 60.0f );
	usleep( 2200000 );
	drawQ( q, 20.0f );
	drawQ( q2, 60.0f );
	snap();
	expect( mixBytes == 0, "buffer not freed after 2 s without use" );
	Call( FF_DEINSTANTIATE_GL, U( 0 ), q.inst );
	Call( FF_DEINSTANTIATE_GL, U( 0 ), q2.inst );
	snap();
	expect( mixBytes == 0, "buffer left after the instances were deleted" );
	setMode( -1 );

	printf( "{\"mode\": \"twopass\", \"twopass_fails\": %d, \"twopass_max_diff\": %.6f, \"blend_err\": %.6f, "
			"\"process_fails\": %d, \"fallback_logs\": %d, \"fallback_first\": %s, \"glerror\": %u}\n",
			fails, twoDiff, blendErr, g_processFails, FallbackLogs(), FallbackFirstJson().c_str(), glGetError() );
	return 0;
}

// ------------------------------------------------------------------ bralnik .lanim (P1)
static std::string ReadAll( const std::string& p )
{
	FILE* f = fopen( p.c_str(), "rb" );
	if( !f )
		return std::string();
	std::string s;
	char buf[ 1 << 16 ];
	size_t n;
	while( ( n = fread( buf, 1, sizeof( buf ), f ) ) > 0 )
		s.append( buf, n );
	fclose( f );
	return s;
}

static bool WriteAll( const std::string& p, const std::string& s )
{
	FILE* f = fopen( p.c_str(), "wb" );
	if( !f )
		return false;
	const bool ok = fwrite( s.data(), 1, s.size(), f ) == s.size();
	return fclose( f ) == 0 && ok;
}

static long HeaderInt( const std::string& s, const std::string& key )
{
	const size_t p = s.find( "\n" + key + " " );
	return p == std::string::npos ? -1 : atol( s.c_str() + p + key.size() + 2 );
}

// Popravi body_sha256 v glavi (enaka dolzina), da test pride do globlje preverbe (indeks, NAL)
static void FixBodySha( std::string& s )
{
	const long hb  = HeaderInt( s, "header_bytes" );
	const size_t p = s.find( "\nbody_sha256 " );
	if( hb <= 0 || p == std::string::npos )
		return;
	const std::string h = lpm::LanimFile::Sha256Hex( (const uint8_t*)s.data() + hb, s.size() - (size_t)hb );
	s.replace( p + 13, 64, h );
}

// Popravi header_sha256 (po spremembi glave), da test pride do preverbe, ki jo zeli zadeti
static void FixHeaderSha( std::string& s )
{
	const size_t e = s.find( "\nend\n" );
	const size_t k = s.find( "\nheader_sha256 " );
	if( e == std::string::npos || k == std::string::npos || k > e )
		return;
	std::string head = s.substr( 0, e + 5 );
	head.replace( k + 15, 64, std::string( 64, '0' ) );
	s.replace( k + 15, 64, lpm::LanimFile::Sha256Hex( (const uint8_t*)head.data(), head.size() ) );
}

static int LanimTest( const char* lanim, const char* lpack, const char* tmpdir )
{
	int fails = 0, checks = 0;
	std::string out;
	auto expect = [&]( const char* name, bool ok, const std::string& err ) {
		++checks;
		if( !ok )
		{
			++fails;
			fprintf( stderr, "FAIL %s: %s\n", name, err.c_str() );
		}
		out += std::string( out.empty() ? "" : "," ) + "\"" + name + "\":" + ( ok ? "true" : "false" );
	};
	lpm::LpackFile pk;
	std::string err;
	if( !pk.Open( lpack, 64, err ) )
	{
		fprintf( stderr, "cannot open lpack: %s\n", err.c_str() );
		return 2;
	}
	const lpm::LpackInfo lp = pk.Info();
	pk.Close();
	// 1. dobra datoteka
	lpm::LanimFile f;
	err.clear();
	bool ok = f.Open( lanim, err ) && f.CheckLpack( lp, err ) && f.VerifyLpackData( lpack, lp, nullptr, err );
	expect( "good_accepted", ok, err );
	if( ok )
	{
		size_t n = 0;
		const uint8_t* p = f.Param( 1, n );
		expect( "good_sps", p && n > 2 && ( ( p[ 0 ] >> 1 ) & 0x3F ) == 33, "sps" );
		f.Frame( f.Info().frames - 1, n );
		expect( "good_last_frame", n > 0, "frame" );
	}
	const std::string good = ReadAll( lanim );
	auto reject = [&]( const char* name, std::string data, bool fixSha, int stage ) {
		// stage 0: Open mora zavrniti; 1: Open sprejme, VerifyLpackData zavrne. fixSha: kontrolni vsoti
		// telesa in glave se popravita, da napako najde globlja preverba
		if( fixSha )
		{
			FixBodySha( data );
			FixHeaderSha( data );
		}
		const std::string path = std::string( tmpdir ) + "/bad_" + name + ".lanim";
		WriteAll( path, data );
		lpm::LanimFile g;
		std::string e;
		const bool opened = g.Open( path, e );
		bool rejected = !opened;
		if( stage == 1 )
			rejected = opened && g.CheckLpack( lp, e ) && !g.VerifyLpackData( lpack, lp, nullptr, e );
		expect( name, rejected, rejected ? e : "accepted" );
		if( rejected )
			out += std::string( ",\"" ) + name + "_reason\":\"" + e + "\"";
		unlink( path.c_str() );
	};
	reject( "truncated", good.substr( 0, good.size() - 100 ), false, 0 );
	{
		std::string s = good;
		s.replace( s.find( "\nversion 1\n" ), 11, "\nversion 2\n" );
		reject( "version", s, true, 0 );
	}
	{
		std::string s = good;
		s[ s.size() - 1 ] ^= 0x40;
		reject( "body_damaged", s, false, 0 );
	}
	{
		std::string s  = good;
		const size_t p = s.find( "\nlpack_sha256 " ) + 14;
		s[ p ]         = s[ p ] == 'a' ? 'b' : 'a';
		reject( "lpack_hash", s, true, 1 );
	}
	{
		std::string s  = good;
		const size_t p = s.find( "\nentry core " ) + 12;
		s[ p ]         = s[ p ] == '2' ? '4' : '2';// izvor prvega vnosa (stevka se spremeni, dolzina ne)
		reject( "header_damaged", s, false, 0 );
	}
	{
		std::string s = good;
		const long io = HeaderInt( s, "index_offset" );
		s[ (size_t)io + 11 ] = (char)0x7f;// velikost slicice nad 2 GB (zunaj datoteke)
		reject( "frame_index", s, true, 0 );
	}
	{
		std::string s  = good;
		const long io  = HeaderInt( s, "index_offset" );
		const long off = (long)( (uint8_t)s[ io ] | ( (uint8_t)s[ io + 1 ] << 8 ) | ( (uint8_t)s[ io + 2 ] << 16 ) | ( (uint8_t)s[ io + 3 ] << 24 ) );
		s[ (size_t)off ] = (char)0x7f;// dolzina prve NAL enote prevelika
		reject( "nal_length", s, true, 0 );
	}
	{
		std::string s  = good;
		const size_t p = s.find( "\natlas " );
		const size_t e = s.find( '\n', p + 1 );
		s.replace( p, e - p, "\natlas 16 16" + std::string( e - p - 12, ' ' ) );// enaka dolzina glave
		reject( "entry_outside_atlas", s, true, 0 );
	}
	{
		std::string s = good;
		s.replace( s.find( "\nend\n" ), 5, "\nenx\n" );
		reject( "no_end", s, false, 0 );
	}
	reject( "foreign_file", ReadAll( lpack ).substr( 0, 1 << 20 ), false, 0 );
	reject( "empty", std::string(), false, 0 );
	{
		lpm::LpackInfo other = lp;
		other.width += 2;
		std::string e;
		expect( "other_lpack_size", f.IsOpen() && !f.CheckLpack( other, e ), e );
		other       = lp;
		other.layers[ 0 ] = "renamed";
		e.clear();
		bool anyEntry = false;
		for( const lpm::LanimEntry& E : f.Info().entries )
			anyEntry = anyEntry || E.layer == lp.layers[ 0 ];
		expect( "other_lpack_names", !anyEntry || !f.CheckLpack( other, e ), e );
	}
	printf( "{\"mode\":\"lanim\",\"checks\":%d,\"failed\":%d,\"entries\":%d,\"frames\":%d,\"atlas\":[%d,%d],\"chroma\":%d,%s}\n", checks, fails,
			(int)f.Info().entries.size(), f.Info().frames, f.Info().atlasW, f.Info().atlasH, f.Info().chroma, out.c_str() );
	return fails ? 1 : 0;
}

// ------------------------------------------------------------------ predvajalnik (P2)
// phys_footprint procesa dekoderja VideoToolbox (VTDecoderXPCService), ki ni bil na seznamu `before`
static std::vector< int > DecoderPids()
{
	std::vector< int > v;
	FILE* f = popen( "pgrep -x VTDecoderXPCService", "r" );
	if( !f )
		return v;
	int pid;
	while( fscanf( f, "%d", &pid ) == 1 )
		v.push_back( pid );
	pclose( f );
	return v;
}

static double DecoderFootprintMB( const std::vector< int >& before )
{
	double best = -1;
	for( int pid : DecoderPids() )
	{
		if( std::find( before.begin(), before.end(), pid ) != before.end() )
			continue;
		char cmd[ 64 ];
		snprintf( cmd, sizeof( cmd ), "footprint %d 2>/dev/null", pid );
		FILE* f = popen( cmd, "r" );
		if( !f )
			continue;
		char line[ 512 ];
		while( fgets( line, sizeof( line ), f ) )
		{
			const char* k = strstr( line, "phys_footprint:" );
			if( !k || strstr( line, "peak" ) )
				continue;
			double v = 0;
			char unit[ 8 ] = { 0 };
			if( sscanf( k + 15, "%lf %7s", &v, unit ) == 2 )
				best = std::max( best, !strcmp( unit, "KB" ) ? v / 1024 : !strcmp( unit, "GB" ) ? v * 1024 : v );
		}
		pclose( f );
	}
	return best;
}

static GLuint LoopProgram( bool exact )
{
	static const char* vs = "#version 410 core\nvoid main(){ vec2 p = vec2((gl_VertexID << 1) & 2, gl_VertexID & 2); gl_Position = vec4(p * 2.0 - 1.0, 0.0, 1.0); }\n";
	// exact: texelFetch v velikosti atlasa (preverba kod); sicer bilinearno vzorcenje v cilj 1080 x 1920 (kot v Areni)
	const char* fs = exact ? "#version 410 core\nuniform sampler2DRect tY; uniform sampler2DRect tC; uniform float cs; uniform ivec2 off; out vec4 o;\n"
							 "void main(){ ivec2 i = ivec2(gl_FragCoord.xy) + off; o = vec4(texelFetch(tY, i).r, texelFetch(tC, ivec2(vec2(i) * cs)).rg, 1.0); }\n"
						   : "#version 410 core\nuniform sampler2DRect tY; uniform sampler2DRect tC; uniform vec2 sz; uniform float cs; out vec4 o;\n"
							 "void main(){ vec2 q = gl_FragCoord.xy / vec2(1080.0, 1920.0) * sz; o = vec4(texture(tY, q).r, texture(tC, q * cs).rg, 1.0); }\n";
	GLuint prog = glCreateProgram();
	const char* src[ 2 ] = { vs, fs };
	GLenum types[ 2 ]    = { GL_VERTEX_SHADER, GL_FRAGMENT_SHADER };
	for( int i = 0; i < 2; ++i )
	{
		GLuint sh = glCreateShader( types[ i ] );
		glShaderSource( sh, 1, &src[ i ], nullptr );
		glCompileShader( sh );
		glAttachShader( prog, sh );
		glDeleteShader( sh );
	}
	glLinkProgram( prog );
	glUseProgram( prog );
	glUniform1i( glGetUniformLocation( prog, "tY" ), 0 );
	glUniform1i( glGetUniformLocation( prog, "tC" ), 1 );
	glUseProgram( 0 );
	return prog;
}

struct Fbo
{
	GLuint fbo = 0, tex = 0;
	int w = 0, h = 0;
	void Make( int W, int H, GLenum fmt )
	{
		w = W;
		h = H;
		glGenTextures( 1, &tex );
		glBindTexture( GL_TEXTURE_2D, tex );
		glTexImage2D( GL_TEXTURE_2D, 0, fmt, W, H, 0, GL_RGBA, fmt == GL_RGBA32F ? GL_FLOAT : GL_UNSIGNED_BYTE, nullptr );
		glGenFramebuffers( 1, &fbo );
		glBindFramebuffer( GL_FRAMEBUFFER, fbo );
		glFramebufferTexture2D( GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, tex, 0 );
		glBindTexture( GL_TEXTURE_2D, 0 );
	}
	void Free()
	{
		glDeleteFramebuffers( 1, &fbo );
		glDeleteTextures( 1, &tex );
	}
};

static void DrawLoop( GLuint prog, GLuint vao, const Fbo& t, GLuint tY, GLuint tC, float sw, float sh, float cs )
{
	glBindFramebuffer( GL_FRAMEBUFFER, t.fbo );
	glViewport( 0, 0, t.w, t.h );
	glUseProgram( prog );
	GLint l = glGetUniformLocation( prog, "sz" );
	if( l >= 0 )
		glUniform2f( l, sw, sh );
	glUniform1f( glGetUniformLocation( prog, "cs" ), cs );
	glActiveTexture( GL_TEXTURE1 );
	glBindTexture( GL_TEXTURE_RECTANGLE, tC );
	glActiveTexture( GL_TEXTURE0 );
	glBindTexture( GL_TEXTURE_RECTANGLE, tY );
	glBindVertexArray( vao );
	glDrawArrays( GL_TRIANGLES, 0, 3 );
	glBindVertexArray( 0 );
	glUseProgram( 0 );
}

static bool WaitStarted( lpm::LoopPlayer& p, double& ms )
{
	const auto t0 = Clock::now();
	while( p.GetState() == lpm::LoopPlayer::STARTING && std::chrono::duration< double >( Clock::now() - t0 ).count() < 10.0 )
		usleep( 1000 );
	ms = std::chrono::duration< double, std::milli >( Clock::now() - t0 ).count();
	return p.GetState() == lpm::LoopPlayer::RUNNING;
}

static std::string JsonEsc( const std::string& in )
{
	std::string o;
	for( char c : in )
	{
		if( c == '"' || c == '\\' )
			o += '\\';
		if( (unsigned char)c >= 32 )
			o += c;
	}
	return o;
}

static int LoopTest( const char* lanim, const char* lpack, const char* ref, int animFrames, int outFps, int fault )
{
	if( !CreateContext() )
		return 2;
	lpm::LpackFile pk;
	std::string err;
	if( !pk.Open( lpack, 64, err ) )
	{
		fprintf( stderr, "lpack: %s\n", err.c_str() );
		return 2;
	}
	const lpm::LpackInfo lp = pk.Info();
	pk.Close();
	GLuint vao = 0;
	glGenVertexArrays( 1, &vao );
	GLuint progE = LoopProgram( true ), progB = LoopProgram( false );
	Fbo exact, out;
	out.Make( 1080, 1920, GL_RGBA8 );
	glFinish();
	const std::vector< int > decBefore = DecoderPids();
	const double fp0 = FootprintMB();// po kontekstu in izhodnem cilju: razlika je predvajalnik
	lpm::LoopPlayer::SetTestFault( fault );
	std::unique_ptr< lpm::LoopPlayer > p( new lpm::LoopPlayer() );
	p->Start( lanim, lpack, lp );
	double startMs = 0;
	bool running   = WaitStarted( *p, startMs );
	if( running && fault == 1 )
	{
		// seja nastane ob prvi zahtevi: napaka seje se pokaze tam
		GLuint ty = 0, tc = 0;
		int shown = -1;
		for( int k = 0; k < 1000 && p->GetState() == lpm::LoopPlayer::RUNNING; ++k )
		{
			p->Acquire( 0, 0, ty, tc, shown );
			usleep( 1000 );
		}
		running = p->GetState() == lpm::LoopPlayer::RUNNING;
	}
	std::string res = "{\"mode\":\"loopplayer\",\"fault\":" + std::to_string( fault ) + ",\"start_ms\":" + std::to_string( startMs );
	if( !running )
	{
		res += ",\"state\":\"failed\",\"error\":\"" + JsonEsc( p->Error() ) + "\"";
		GLuint ty = 0, tc = 0;
		int shown = -1;
		const bool acq = p->Acquire( 0, 0, ty, tc, shown );
		p->Stop();
		p.reset();
		res += std::string( ",\"acquire_after_fail\":" ) + ( acq ? "true" : "false" ) + "}";
		out.Free();
		glDeleteProgram( progE );
		glDeleteProgram( progB );
		printf( "%s\n", res.c_str() );
		lpm::LoopPlayer::SetTestFault( 0 );
		return ( fault == 1 || fault == 5 ) && !acq ? 0 : 1;
	}
	const lpm::LanimInfo info = p->Info();
	const int N = info.frames;
	const bool sub = info.chroma == 420;
	const float cs = sub ? 0.5f : 1.0f;
	const double fpStarted = FootprintMB();
	const bool checkCodes = fault == 0 && strcmp( ref, "-" );
	if( checkCodes )
		exact.Make( info.atlasW, info.atlasH, GL_RGBA32F );
	// ---- 1. kode v GL proti ffmpeg (slicici 0 in N/2): skok na slicico, zahteva, dokler ni prikazana
	long badPx = 0, checkedPx = 0;
	double maxDiff = 0;
	if( checkCodes )
	{
		const size_t W = (size_t)info.atlasW, H = (size_t)info.atlasH, CW = sub ? W / 2 : W, CH = sub ? H / 2 : H;
		const size_t per = W * H + 2 * CW * CH;
		FILE* rf = fopen( ref, "rb" );
		std::vector< uint16_t > rb( per );
		std::vector< float > px( W * H * 4 );
		for( int f : { 0, N / 2, N - 1 } )
		{
			GLuint ty = 0, tc = 0;
			int shown = -1;
			for( int k = 0; k < 2000 && shown != f; ++k )
			{
				p->Acquire( f, f, ty, tc, shown );
				if( shown != f )
					usleep( 1000 );
			}
			if( shown != f || !rf )
			{
				badPx = -1;
				break;
			}
			fseek( rf, (long)( per * 2 * (size_t)f ), SEEK_SET );
			fread( rb.data(), 2, per, rf );
			DrawLoop( progE, vao, exact, ty, tc, 0, 0, cs );
			glReadPixels( 0, 0, (GLsizei)W, (GLsizei)H, GL_RGBA, GL_FLOAT, px.data() );
			for( size_t y = 0; y < H; ++y )
				for( size_t x = 0; x < W; ++x )
				{
					const float* g      = px.data() + ( y * W + x ) * 4;
					const size_t cy = sub ? y / 2 : y, cx = sub ? x / 2 : x;
					const double vy = rb[ y * W + x ], vu = rb[ W * H + cy * CW + cx ], vv = rb[ W * H + CW * CH + cy * CW + cx ];
					const double d = std::max( fabs( g[ 0 ] * 65535.0 / 64.0 - vy ), std::max( fabs( g[ 1 ] * 65535.0 / 64.0 - vu ), fabs( g[ 2 ] * 65535.0 / 64.0 - vv ) ) );
					maxDiff = std::max( maxDiff, d );
					badPx += d > 0.01;
					++checkedPx;
				}
		}
		if( rf )
			fclose( rf );
		GLuint ty0 = 0, tc0 = 0;
		int sh0 = -1;
		p->Acquire( 0, 0, ty0, tc0, sh0 );// vrnemo zahtevo na zacetek loopa
	}
	// ogrevanje: do prve dekodirane slicice 0 (plugin do takrat risi staticno), da kadenca meri stalno stanje
	// (pri vbrizganih napakah ne: tam se meri zacetek)
	bool warmupOk   = fault != 0;
	double warmupMs = 0.0;
	if( fault == 0 )
	{
		const auto w0 = Clock::now();
		GLuint ty0 = 0, tc0 = 0;
		int sh0 = -1;
		// v taktu gostitelja (kot plugin): zamenjan slot se sprosti po enem izhodnem frame-u
		for( int k = 0; k < 2000 && sh0 != 0; ++k )
			if( !p->Acquire( 0, 0, ty0, tc0, sh0 ) || sh0 != 0 )
				usleep( 1000 );
		usleep( (useconds_t)( 1000000 / std::max( outFps, 1 ) ) );
		p->Acquire( 0, 0, ty0, tc0, sh0 );
		warmupOk = sh0 == 0;
		warmupMs = std::chrono::duration< double, std::milli >( Clock::now() - w0 ).count();
	}
	// ---- 2. kadenca: animFrames slicic loopa v realnem casu, izhod outFps, prosti tek (indeks = cas * fps).
	// Celovitost (z ref): vsak izhodni frame se pas atlasa (16 vrstic iz sredine, texelFetch) zapise v
	// majhen cilj in asinhrono prebere (PBO, 4 v obdelavi): ce bi dekoder prepisal povrsino, ki jo GPU se bere,
	// bi pas vseboval drugo slicico kot prikazano.
	const int outFrames = (int)( (long)animFrames * outFps / info.fps );
	double acqMax = 0, acqSum = 0, fp60 = 0, dec60 = -1;
	long shownWrong = 0, noFrame = 0, firstWrong = -1, integrityBad = 0, integrityChecked = 0;
	const int stripY = info.atlasH / 2, stripH = 16, AW = info.atlasW;
	Fbo strip;
	GLuint pbo[ 4 ]  = { 0, 0, 0, 0 };
	int pboFrame[ 4 ] = { -1, -1, -1, -1 };
	// referenca: samo vrstice pasu iz datoteke (po slicicah, ne cel video v RAM)
	FILE* rfa = checkCodes ? fopen( ref, "rb" ) : nullptr;
	const size_t CWs = sub ? (size_t)AW / 2 : (size_t)AW, CHs = sub ? (size_t)info.atlasH / 2 : (size_t)info.atlasH;
	const size_t perF = (size_t)AW * info.atlasH + 2 * CWs * CHs;
	const int cy0 = sub ? stripY / 2 : stripY, cRows = sub ? stripH / 2 : stripH;
	std::vector< uint16_t > refY( (size_t)AW * stripH ), refU( CWs * (size_t)cRows ), refV( CWs * (size_t)cRows );
	auto readStrip = [&]( int f ) -> bool {
		const long base = (long)( perF * 2 * (size_t)f );
		return fseek( rfa, base + (long)( (size_t)stripY * AW * 2 ), SEEK_SET ) == 0 && fread( refY.data(), 2, refY.size(), rfa ) == refY.size() &&
			   fseek( rfa, base + (long)( ( (size_t)AW * info.atlasH + (size_t)cy0 * CWs ) * 2 ), SEEK_SET ) == 0 &&
			   fread( refU.data(), 2, refU.size(), rfa ) == refU.size() &&
			   fseek( rfa, base + (long)( ( (size_t)AW * info.atlasH + CWs * CHs + (size_t)cy0 * CWs ) * 2 ), SEEK_SET ) == 0 &&
			   fread( refV.data(), 2, refV.size(), rfa ) == refV.size();
	};
	if( rfa )
	{
		strip.Make( AW, stripH, GL_RGBA32F );
		glGenBuffers( 4, pbo );
		for( GLuint b : pbo )
		{
			glBindBuffer( GL_PIXEL_PACK_BUFFER, b );
			glBufferData( GL_PIXEL_PACK_BUFFER, (GLsizeiptr)AW * stripH * 16, nullptr, GL_STREAM_READ );
		}
		glBindBuffer( GL_PIXEL_PACK_BUFFER, 0 );
	}
	GLuint progS = rfa ? LoopProgram( true ) : 0;
	(void)perF;
	auto checkPbo = [&]( int k ) {
		if( pboFrame[ k ] < 0 || !rfa )
			return;
		glBindBuffer( GL_PIXEL_PACK_BUFFER, pbo[ k ] );
		const float* g = (const float*)glMapBuffer( GL_PIXEL_PACK_BUFFER, GL_READ_ONLY );
		if( g )
		{
			bool bad = !readStrip( pboFrame[ k ] );
			for( int y = 0; y < stripH && !bad; ++y )
				for( int x = 0; x < AW && !bad; ++x )
				{
					const size_t cy = sub ? (size_t)y / 2 : (size_t)y, cx = sub ? (size_t)x / 2 : (size_t)x;
					const float* q  = g + ( (size_t)y * AW + x ) * 4;
					bad = fabs( q[ 0 ] * 65535.0 / 64.0 - refY[ (size_t)y * AW + x ] ) > 0.01 || fabs( q[ 1 ] * 65535.0 / 64.0 - refU[ cy * CWs + cx ] ) > 0.01 ||
						  fabs( q[ 2 ] * 65535.0 / 64.0 - refV[ cy * CWs + cx ] ) > 0.01;
				}
			integrityBad += bad;
			++integrityChecked;
			glUnmapBuffer( GL_PIXEL_PACK_BUFFER );
		}
		glBindBuffer( GL_PIXEL_PACK_BUFFER, 0 );
		pboFrame[ k ] = -1;
	};
	const lpm::LoopPlayer::Stats s0 = p->GetStats();
	struct rusage ru0;
	getrusage( RUSAGE_SELF, &ru0 );
	const auto t0 = Clock::now();
	for( int i = 0; i < outFrames; ++i )
	{
		const auto due = t0 + std::chrono::microseconds( (long long)i * 1000000 / outFps );
		while( Clock::now() < due )
			usleep( 200 );
		const int f  = (int)( (long long)i * info.fps / outFps % N );
		const int nx = (int)( (long long)( i + 1 ) * info.fps / outFps % N );// naslednji izhodni frame (kot plugin iz ure)
		GLuint ty = 0, tc = 0;
		int shown = -1;
		const auto a = Clock::now();
		const bool ok = p->Acquire( f, nx, ty, tc, shown );
		const double ms = std::chrono::duration< double, std::milli >( Clock::now() - a ).count();
		acqMax = std::max( acqMax, ms );
		acqSum += ms;
		if( !ok )
		{
			++noFrame;
			continue;
		}
		if( shown != f && firstWrong < 0 )
			firstWrong = i;
		shownWrong += shown != f;
		DrawLoop( progB, vao, out, ty, tc, (float)info.atlasW, (float)info.atlasH, cs );
		if( progS )
		{
			// pas atlasa (vrstice stripY..stripY+15) v majhen cilj
			const int k = i % 4;
			checkPbo( k );
			glBindFramebuffer( GL_FRAMEBUFFER, strip.fbo );
			glViewport( 0, 0, AW, stripH );
			glUseProgram( progS );
			glUniform1f( glGetUniformLocation( progS, "cs" ), cs );
			glUniform2i( glGetUniformLocation( progS, "off" ), 0, stripY );
			glActiveTexture( GL_TEXTURE1 );
			glBindTexture( GL_TEXTURE_RECTANGLE, tc );
			glActiveTexture( GL_TEXTURE0 );
			glBindTexture( GL_TEXTURE_RECTANGLE, ty );
			glBindVertexArray( vao );
			glDrawArrays( GL_TRIANGLES, 0, 3 );
			glBindVertexArray( 0 );
			glBindBuffer( GL_PIXEL_PACK_BUFFER, pbo[ k ] );
			glReadPixels( 0, 0, AW, stripH, GL_RGBA, GL_FLOAT, nullptr );
			glBindBuffer( GL_PIXEL_PACK_BUFFER, 0 );
			pboFrame[ k ] = shown;
		}
		glFlush();
	}
	glFinish();
	// pomnilnik po zanki (seja se tece): popen footprint traja ~0,1 s in bi v zanki sam povzrocil zamudo
	fp60  = FootprintMB();
	dec60 = DecoderFootprintMB( decBefore );
	for( int k = 0; k < 4; ++k )
		checkPbo( k );
	if( progS )
	{
		glDeleteBuffers( 4, pbo );
		strip.Free();
		glDeleteProgram( progS );
	}
	if( rfa )
		fclose( rfa );
	const double wall = std::chrono::duration< double >( Clock::now() - t0 ).count();
	struct rusage ru1;
	getrusage( RUSAGE_SELF, &ru1 );
	const double cpu = ( ru1.ru_utime.tv_sec - ru0.ru_utime.tv_sec + ru1.ru_stime.tv_sec - ru0.ru_stime.tv_sec ) +
					   ( ru1.ru_utime.tv_usec - ru0.ru_utime.tv_usec + ru1.ru_stime.tv_usec - ru0.ru_stime.tv_usec ) / 1e6;
	// klip ne risi vec (brez klicev Acquire): nit po kIdleSessionSec sama zapre sejo dekoderja
	int sessionsIdle = -1;
	if( fault == 0 )
	{
		usleep( (useconds_t)( ( lpm::LoopPlayer::kIdleSessionSec + 0.7 ) * 1e6 ) );
		sessionsIdle = lpm::LoopPlayer::SessionCount();
	}
	const lpm::LoopPlayer::Stats st = p->GetStats();
	const std::string state = p->GetState() == lpm::LoopPlayer::RUNNING ? "running" : "failed";
	const std::string perr  = p->GetState() == lpm::LoopPlayer::RUNNING ? "" : JsonEsc( p->Error() );
	const double fpEnd = FootprintMB();
	p->Stop();
	p.reset();
	const double fpStop = FootprintMB();
	// ---- 3. zivljenjski cikel: 12 x (start, 30 izrisov, stop); rast od 2. do zadnjega cikla
	double fpCycle2 = 0, fpCycleEnd = 0;
	int cyclesDone = 0;
	if( fault == 0 )
	{
		for( int c = 0; c < 12; ++c )
		{
			std::unique_ptr< lpm::LoopPlayer > q( new lpm::LoopPlayer() );
			q->Start( lanim, lpack, lp );
			double ms;
			if( !WaitStarted( *q, ms ) )
				break;
			for( int i = 0; i < 30; ++i )
			{
				GLuint ty = 0, tc = 0;
				int shown = -1;
				if( q->Acquire( i % N, ( i + 1 ) % N, ty, tc, shown ) )
					DrawLoop( progB, vao, out, ty, tc, (float)info.atlasW, (float)info.atlasH, cs );
				glFlush();
				usleep( 16000 );
			}
			glFinish();
			q->Stop();
			q.reset();
			if( c == 1 )
				fpCycle2 = FootprintMB();
			fpCycleEnd = FootprintMB();
			++cyclesDone;
		}
	}
	if( checkCodes )
		exact.Free();
	out.Free();
	glDeleteProgram( progE );
	glDeleteProgram( progB );
	glDeleteVertexArrays( 1, &vao );
	lpm::LoopPlayer::SetTestFault( 0 );
	char buf[ 4096 ];
	snprintf( buf, sizeof( buf ),
			  ",\"state\":\"%s\",\"error\":\"%s\",\"atlas\":[%d,%d],\"chroma\":%d,\"frames\":%d,\"hash_ms\":%.1f,"
			  "\"gl_vs_ffmpeg_bad_px\":%ld,\"gl_vs_ffmpeg_checked_px\":%ld,\"gl_vs_ffmpeg_max_diff\":%.4f,"
			  "\"out_frames\":%d,\"anim_frames\":%d,\"wall_s\":%.2f,\"late\":%ld,\"requests\":%ld,\"shown_wrong\":%ld,\"first_wrong\":%ld,\"no_frame\":%ld,"
			  "\"integrity_checked\":%ld,\"integrity_bad\":%ld,"
			  "\"decoded\":%ld,\"decode_errors\":%ld,\"surfaces\":%ld,\"acquire_ms_mean\":%.4f,\"acquire_ms_max\":%.3f,\"cpu_pct_one_core\":%.1f,"
			  "\"footprint_mb\":{\"before\":%.1f,\"started\":%.1f,\"running\":%.1f,\"end\":%.1f,\"after_stop\":%.1f,\"cycle2\":%.1f,\"cycle12\":%.1f},"
			  "\"decoder_footprint_mb\":%.1f,\"lifecycle_growth_mb\":%.2f,\"lifecycle_cycles\":%d,\"warmup_ok\":%d,\"warmup_ms\":%.1f,\"sessions_after_idle\":%d}",
			  state.c_str(), perr.c_str(), info.atlasW, info.atlasH, info.chroma, N, s0.hashMs, badPx, checkedPx, maxDiff, outFrames, animFrames, wall,
			  st.late - s0.late, st.requests - s0.requests, shownWrong, firstWrong, noFrame, integrityChecked, integrityBad, st.decoded, st.decodeErrors, st.surfaces, acqSum / std::max( outFrames, 1 ),
			  acqMax, 100.0 * cpu / wall, fp0, fpStarted, fp60, fpEnd, fpStop, fpCycle2, fpCycleEnd, dec60, fpCycleEnd - fpCycle2, cyclesDone,
			  warmupOk ? 1 : 0, warmupMs, sessionsIdle );
	res += buf;
	printf( "%s\n", res.c_str() );
	if( getenv( "LPM_FOOTPRINT" ) )
	{
		char cmd[ 64 ];
		snprintf( cmd, sizeof( cmd ), "footprint %d 1>&2", (int)getpid() );
		system( cmd );
	}
	return 0;
}

// ------------------------------------------------------------------ bit-identiteta in animiran izris (P3)
#include <CommonCrypto/CommonDigest.h>

static void (*g_setLoopFrame)( int )                     = nullptr;
static void (*g_loopStatus)( int*, int*, int*, int* )    = nullptr;

static void LoopHooks()
{
	g_setLoopFrame = (void ( * )( int ))dlsym( g_bundle, "LpmTestSetLoopFrame" );
	g_loopStatus   = (void ( * )( int*, int*, int*, int* ))dlsym( g_bundle, "LpmTestLoopStatus" );
}

static bool LoopStatus( int& frame, int& players, int& threads, int& sessions )
{
	if( !g_loopStatus )
		return false;
	g_loopStatus( &frame, &players, &threads, &sessions );
	return true;
}

static std::string LoopStatusJson()
{
	int f = -1, live = 0, threads = 0, sessions = 0;
	if( g_loopStatus )
		g_loopStatus( &f, &live, &threads, &sessions );
	char b[ 128 ];
	snprintf( b, sizeof( b ), "{\"frame\":%d,\"players\":%d,\"threads\":%d,\"sessions\":%d}", f, live, threads, sessions );
	return b;
}

static void HashTarget( Target& t, CC_SHA256_CTX& c, std::vector< uint16_t >& buf )
{
	buf.resize( (size_t)t.w * t.h * 4 );
	glBindFramebuffer( GL_FRAMEBUFFER, t.fbo );
	glReadPixels( 0, 0, t.w, t.h, GL_RGBA, GL_HALF_FLOAT, buf.data() );
	glBindFramebuffer( GL_FRAMEBUFFER, 0 );
	CC_SHA256_Update( &c, buf.data(), (CC_LONG)( buf.size() * 2 ) );
}

static int HashLooks( const char* bundle, const char* lpack, int w, int h, int loopOn, const char* animOff )
{
	if( !CreateContext() || !LoadBundle( bundle ) )
		return 2;
	LoopHooks();
	Plugin pl;
	if( !InitPlugin( pl, w, h ) )
		return 2;
	Target t;
	t.Create( w, h );
	if( loopOn >= 0 && pl.Has( "Loop" ) )
		pl.SetF( "Loop", (float)loopOn );
	int frames = 0;
	double maxMs = 0, totMs = 0;
	if( !LoadScene( pl, t, lpack, frames, maxMs, totMs ) )
	{
		fprintf( stderr, "scene not ready\n" );
		return 2;
	}
	std::vector< int > off;
	for( const char* p = animOff; p && *p; )
	{
		off.push_back( atoi( p ) );
		p = strchr( p, ',' );
		p = p ? p + 1 : nullptr;
	}
	auto dimOff = [&]() {
		for( int g : off )
			pl.SetF( "G" + std::to_string( g ) + " Dimmer", 0.0f );
	};
	dimOff();
	std::vector< uint16_t > buf;
	std::string out = "{\"mode\":\"hashlooks\",\"bundle\":\"" + std::string( bundle ) + "\",\"loop\":" + std::to_string( loopOn );
	CC_SHA256_CTX all;
	CC_SHA256_Init( &all );
	auto scenario = [&]( const char* name, int n, std::function< void( int ) > step ) {
		CC_SHA256_CTX c;
		CC_SHA256_Init( &c );
		for( int i = 0; i < n; ++i )
		{
			step( i );
			Frame( pl, t, 128.0f );
			HashTarget( t, c, buf );
			CC_SHA256_Update( &all, buf.data(), (CC_LONG)( buf.size() * 2 ) );
		}
		unsigned char md[ CC_SHA256_DIGEST_LENGTH ];
		CC_SHA256_Final( md, &c );
		char hx[ 17 ];
		for( int i = 0; i < 8; ++i )
			snprintf( hx + 2 * i, 3, "%02x", md[ i ] );
		out += std::string( ",\"" ) + name + "\":\"" + hx + "\",\"" + name + "_loop\":" + LoopStatusJson();
	};
	g_simTime = 0.0;
	scenario( "base", 3, []( int ) {} );
	scenario( "master", 3, [&]( int i ) {
		if( i == 0 )
		{
			pl.SetF( "Master", 60.0f );
			pl.SetF( "Exposure", 0.5f );
		}
	} );
	scenario( "colors", 3, [&]( int i ) {
		if( i == 0 )
		{
			pl.SetF( "G1 Color", 0.3f );
			pl.SetF( "G1 Color Sat", 1.0f );
			pl.SetF( "G2 Dimmer", 40.0f );
			dimOff();
		}
	} );
	scenario( "fx", 30, [&]( int i ) {
		if( i == 0 )
		{
			pl.SetF( "G1 FX A", 1.0f );
			pl.SetF( "G2 FX A", 1.0f );
			pl.SetF( "G3 FX B", 1.0f );
		}
	} );
	scenario( "colfx", 20, [&]( int i ) {
		if( i == 0 )
		{
			pl.SetF( "G3 Col FX", 1.0f );
			pl.SetF( "Col Palette", 1.0f );
		}
	} );
	scenario( "flash", 10, [&]( int i ) { pl.SetF( "G2 Flash", i < 5 ? 1.0f : 0.0f ); } );
	scenario( "tonemap", 3, [&]( int i ) {
		if( i == 0 )
		{
			pl.SetF( "G1 FX A", 0.0f );
			pl.SetF( "G2 FX A", 0.0f );
			pl.SetF( "G3 FX B", 0.0f );
			pl.SetF( "G3 Col FX", 0.0f );
			pl.SetF( "Tonemap", 1.0f );
			pl.SetF( "Dither", 0.0f );
		}
	} );
	scenario( "blackout", 3, [&]( int i ) { pl.SetF( "Blackout", i == 1 ? 1.0f : 0.0f ); } );
	unsigned char md[ CC_SHA256_DIGEST_LENGTH ];
	CC_SHA256_Final( md, &all );
	// Mirovanje (brez hasha): 3,5 s pri 30 fps; animirani skupini (animOff) ostaneta ugasnjeni -> plugin po 3 s
	// odklopi predvajalnik (0 sej, 0 niti). Nato skupini prizgemo: animacija se mora vrniti.
	if( !off.empty() && loopOn == 1 )
	{
		const auto t0 = Clock::now();
		while( std::chrono::duration< double >( Clock::now() - t0 ).count() < 3.5 )
		{
			Frame( pl, t, 128.0f );
			glFlush();
			usleep( 33000 );
		}
		glFinish();
		// nit za pospravljanje (Dispose) zapre sejo asinhrono: pocakamo, da stevci padejo (najvec 3 s)
		for( int i = 0; i < 300; ++i )
		{
			int f = -1, players = 0, th = 0, se = 0;
			if( !LoopStatus( f, players, th, se ) || players + th + se == 0 )
				break;
			Frame( pl, t, 128.0f );
			glFinish();
			usleep( 10000 );
		}
		out += ",\"idle_loop\":" + LoopStatusJson();
		{
			for( int g : off )
				pl.SetF( "G" + std::to_string( g ) + " Dimmer", 100.0f );
			const auto r0 = Clock::now();
			int f = -1, players = 0, th = 0, se = 0;
			double ms = -1;
			for( int i = 0; i < 300; ++i )
			{
				Frame( pl, t, 128.0f );
				glFinish();
				if( LoopStatus( f, players, th, se ) && f >= 0 )
				{
					ms = std::chrono::duration< double, std::milli >( Clock::now() - r0 ).count();
					break;
				}
				usleep( 10000 );
			}
			out += ",\"resume_ms\":" + std::to_string( ms ) + ",\"resume_loop\":" + LoopStatusJson();
		}
	}
	char hx[ 65 ];
	for( int i = 0; i < 32; ++i )
		snprintf( hx + 2 * i, 3, "%02x", md[ i ] );
	out += std::string( ",\"all\":\"" ) + hx + "\",\"fallback_logs\":" + std::to_string( FallbackLogs() ) + ",\"process_fails\":" +
		   std::to_string( g_processFails ) + "}";
	Call( FF_DEINSTANTIATE_GL, U( 0 ), pl.inst );
	printf( "%s\n", out.c_str() );
	return 0;
}

static int AnimFrames( const char* bundle, const char* lpack, const char* outdir, const char* list, int w, int h )
{
	if( !CreateContext() || !LoadBundle( bundle ) )
		return 2;
	LoopHooks();
	if( !g_setLoopFrame || !g_loopStatus )
	{
		fprintf( stderr, "bundle has no loop test hooks\n" );
		return 2;
	}
	// LPM_FAULT=k: vbrizgana napaka predvajalnika (LoopPlayer::SetTestFault), npr. 2 = dekoder od slicice 5
	auto setFault = (void ( * )( int ))dlsym( g_bundle, "LpmTestLoopFault" );
	if( setFault && getenv( "LPM_FAULT" ) )
		setFault( atoi( getenv( "LPM_FAULT" ) ) );
	Plugin pl;
	if( !InitPlugin( pl, w, h ) )
		return 2;
	Target t;
	t.Create( w, h );
	pl.SetF( "Loop", 1.0f );
	pl.SetF( "Dither", 0.0f );
	int frames = 0;
	double maxMs = 0, totMs = 0;
	if( !LoadScene( pl, t, lpack, frames, maxMs, totMs ) )
		return 2;
	std::string out = "{\"mode\":\"animframes\",\"frames\":[";
	std::vector< uint16_t > buf( (size_t)w * h * 4 );
	bool first = true;
	int bad    = 0;
	for( const char* p = list; p && *p; )
	{
		const int k = atoi( p );
		p           = strchr( p, ',' );
		p           = p ? p + 1 : nullptr;
		g_setLoopFrame( k );
		int f = -1, live = 0, th = 0, se = 0, tries = 0;
		for( ; tries < 2000; ++tries )
		{
			Frame( pl, t, 128.0f );
			glFinish();
			g_loopStatus( &f, &live, &th, &se );
			if( f == k )
				break;
			usleep( 2000 );
		}
		// se en izris z isto slicico (prvi miren frame gre v predpomnilnik: preverimo tudi to pot)
		Frame( pl, t, 128.0f );
		Frame( pl, t, 128.0f );
		glBindFramebuffer( GL_FRAMEBUFFER, t.fbo );
		glReadPixels( 0, 0, w, h, GL_RGBA, GL_HALF_FLOAT, buf.data() );
		glBindFramebuffer( GL_FRAMEBUFFER, 0 );
		const std::string path = std::string( outdir ) + "/frame_" + std::to_string( k ) + ".f16";
		WriteAll( path, std::string( (const char*)buf.data(), buf.size() * 2 ) );
		bad += f != k;
		out += std::string( first ? "" : "," ) + "{\"k\":" + std::to_string( k ) + ",\"shown\":" + std::to_string( f ) + ",\"tries\":" +
			   std::to_string( tries ) + ",\"sessions\":" + std::to_string( se ) + "}";
		first = false;
	}
	for( int i = 0; i < 5; ++i )
		Frame( pl, t, 128.0f );
	glFinish();
	usleep( 50000 );
	out += "],\"fallback_logs\":" + std::to_string( FallbackLogs() ) + ",\"failed\":" + std::to_string( bad ) + ",\"loop_after\":" + LoopStatusJson() +
		   ",\"fallback_first\":" + FallbackFirstJson() + "}";
	Call( FF_DEINSTANTIATE_GL, U( 0 ), pl.inst );
	printf( "%s\n", out.c_str() );
	return bad ? 1 : 0;
}

static int AnimPaced( const char* bundle, const char* lpack, int w, int h, int fps, double seconds )
{
	if( !CreateContext() || !LoadBundle( bundle ) )
		return 2;
	LoopHooks();
	Plugin pl;
	if( !InitPlugin( pl, w, h ) )
		return 2;
	Target t;
	t.Create( w, h );
	int frames = 0;
	double maxMs = 0, totMs = 0;
	if( !LoadScene( pl, t, lpack, frames, maxMs, totMs ) )
		return 2;
	int f = -1, players = 0, th = 0, se = 0;
	for( int i = 0; i < 300 && f < 0; ++i )
	{
		Frame( pl, t, 128.0f );
		glFinish();
		usleep( 5000 );
		if( !LoopStatus( f, players, th, se ) )
			break;
	}
	std::vector< double > ms;
	const auto t0 = Clock::now();
	for( long i = 0;; ++i )
	{
		const auto due = t0 + std::chrono::microseconds( (long long)( i * 1000000.0 / fps ) );
		if( std::chrono::duration< double >( due - t0 ).count() > seconds )
			break;
		while( Clock::now() < due )
			usleep( 200 );
		const auto a = Clock::now();
		Frame( pl, t, 128.0f );
		glFinish();
		ms.push_back( std::chrono::duration< double, std::milli >( Clock::now() - a ).count() );
	}
	LoopStatus( f, players, th, se );
	printf( "{\"mode\":\"animpaced\",\"fps\":%d,\"frames\":%d,\"frame_ms_mean\":%.4f,\"frame_ms_p50\":%.4f,\"frame_ms_p95\":%.4f,\"loop_frame\":%d,"
			"\"sessions\":%d,\"fallback_logs\":%d}\n",
			fps, (int)ms.size(), Mean( ms ), Pct( ms, 0.5 ), Pct( ms, 0.95 ), f, se, FallbackLogs() );
	Call( FF_DEINSTANTIATE_GL, U( 0 ), pl.inst );
	return 0;
}

static int AnimBeat( const char* bundle, const char* lpack, int sync, float bpm, double seconds )
{
	if( sync < 1 || sync > 6 )
	{
		fprintf( stderr, "sync must be 1..6\n" );
		return 2;
	}
	// stevilo slicic iz .lanim ob paketu
	std::string la = lpack;
	if( la.size() > 6 && la.compare( la.size() - 6, 6, ".lpack" ) == 0 )
		la.resize( la.size() - 6 );
	lpm::LanimFile lf;
	std::string lerr;
	if( !lf.Open( la + ".lanim", lerr ) )
	{
		fprintf( stderr, "lanim: %s\n", lerr.c_str() );
		return 2;
	}
	const int N = lf.Info().frames;
	lf.Close();
	if( !CreateContext() || !LoadBundle( bundle ) )
		return 2;
	LoopHooks();
	auto want = (int ( * )())dlsym( g_bundle, "LpmTestLoopWant" );
	if( !want || !g_loopStatus )
		return 2;
	Plugin pl;
	if( !InitPlugin( pl, 540, 960 ) )
		return 2;
	Target t;
	t.Create( 540, 960 );
	pl.SetF( "Loop", 1.0f );
	pl.SetF( "Loop Sync", (float)sync );
	int frames = 0;
	double maxMs = 0, totMs = 0;
	g_simTime = 0.0;
	if( !LoadScene( pl, t, lpack, frames, maxMs, totMs ) )
		return 2;
	static const double kBeats[] = { 0, 0.5, 1, 2, 4, 8, 16 };
	g_simTime = 0.0;// ura od zacetka meritve z BPM testa (nalaganje je teklo s 128 BPM)
	int f = -1, players = 0, th = 0, se = 0;
	long wrong = 0, steady = 0, advanced = 0, jumpFrames = -1;
	int lastWant = -1;
	double simStart = -1;
	const int total = (int)( seconds * 60 );
	const int jumpAt = total / 2;
	const auto t0 = Clock::now();
	for( int i = 0; i < total; ++i )
	{
		const auto due = t0 + std::chrono::microseconds( (long long)i * 1000000 / 60 );
		while( Clock::now() < due )
			usleep( 200 );
		if( i == jumpAt )
			g_simTime += 0.37;// skok faze takta (resinhronizacija gostitelja)
		Frame( pl, t, bpm );
		glFlush();
		LoopStatus( f, players, th, se );
		const int w = want();
		if( w < 0 )
			continue;
		if( simStart < 0 )
			simStart = g_simTime;
		if( lastWant >= 0 && i != jumpAt )
			advanced += ( w - lastWant + N ) % N;
		lastWant = w;
		if( i > 30 && i < jumpAt )
		{
			++steady;
			wrong += f != w;
			if( f != w && getenv( "LPM_TRACE" ) )
				fprintf( stderr, "TRACE i=%d want=%d shown=%d sim=%.4f\n", i, w, f, g_simTime );
		}
		if( i >= jumpAt && jumpFrames < 0 && f == w )
			jumpFrames = i - jumpAt;
	}
	// pricakovan premik zahtev: (cas simulacije brez skoka) x BPM / 60 / dolzina loopa x stevilo slicic
	const double expected = ( g_simTime - simStart - 0.37 ) * bpm / 60.0 / kBeats[ sync ] * N;
	printf( "{\"mode\":\"animbeat\",\"sync\":%d,\"bpm\":%.1f,\"steady_frames\":%ld,\"shown_not_wanted\":%ld,\"want_advanced\":%ld,"
			"\"want_expected\":%.1f,\"jump_frames_to_target\":%ld,\"sessions\":%d,\"fallback_logs\":%d}\n",
			sync, bpm, steady, wrong, advanced, expected, jumpFrames, se, FallbackLogs() );
	Call( FF_DEINSTANTIATE_GL, U( 0 ), pl.inst );
	return 0;
}

int main( int argc, char** argv )
{
	@autoreleasepool
	{
		if( argc >= 2 && !strcmp( argv[ 1 ], "effects" ) )
			return TestEffects();
		if( argc >= 7 && !strcmp( argv[ 1 ], "animbeat" ) )
			return AnimBeat( argv[ 2 ], argv[ 3 ], atoi( argv[ 4 ] ), (float)atof( argv[ 5 ] ), atof( argv[ 6 ] ) );
		if( argc >= 8 && !strcmp( argv[ 1 ], "animpaced" ) )
			return AnimPaced( argv[ 2 ], argv[ 3 ], atoi( argv[ 4 ] ), atoi( argv[ 5 ] ), atoi( argv[ 6 ] ), atof( argv[ 7 ] ) );
		if( argc >= 6 && !strcmp( argv[ 1 ], "hashlooks" ) )
			return HashLooks( argv[ 2 ], argv[ 3 ], atoi( argv[ 4 ] ), atoi( argv[ 5 ] ), argc > 6 ? atoi( argv[ 6 ] ) : -1, argc > 7 ? argv[ 7 ] : "" );
		if( argc >= 6 && !strcmp( argv[ 1 ], "animframes" ) )
			return AnimFrames( argv[ 2 ], argv[ 3 ], argv[ 4 ], argv[ 5 ], argc > 7 ? atoi( argv[ 6 ] ) : 1080, argc > 7 ? atoi( argv[ 7 ] ) : 1920 );
		if( argc >= 5 && !strcmp( argv[ 1 ], "loopplayer" ) )
			return LoopTest( argv[ 2 ], argv[ 3 ], argv[ 4 ], argc > 5 ? atoi( argv[ 5 ] ) : 600, argc > 6 ? atoi( argv[ 6 ] ) : 60,
							 argc > 7 ? atoi( argv[ 7 ] ) : 0 );
		if( argc >= 5 && !strcmp( argv[ 1 ], "lanim" ) )
			return LanimTest( argv[ 2 ], argv[ 3 ], argv[ 4 ] );
		if( argc >= 3 && !strcmp( argv[ 1 ], "params" ) )
			return Params( argv[ 2 ] );
		if( argc >= 5 && !strcmp( argv[ 1 ], "scenarios" ) )
			return Scenarios( argv[ 2 ], argv[ 3 ], argv[ 4 ] );
		if( argc >= 5 && !strcmp( argv[ 1 ], "render" ) )
		{
			if( !CreateContext() )
				return 2;
			int w = argc > 6 ? atoi( argv[ 5 ] ) : 1280, h = argc > 6 ? atoi( argv[ 6 ] ) : 720;
			return Render( argv[ 2 ], argv[ 3 ], argv[ 4 ], w, h );
		}
		if( argc >= 5 && !strcmp( argv[ 1 ], "loadbench" ) )
		{
			int w = argc > 6 ? atoi( argv[ 5 ] ) : 1280, h = argc > 6 ? atoi( argv[ 6 ] ) : 720;
			return LoadBench( argv[ 2 ], argv[ 3 ], argv[ 4 ], w, h, argc > 7 ? atoi( argv[ 7 ] ) : 0, argc > 8 ? std::max( 1, atoi( argv[ 8 ] ) ) : 60 );
		}
		if( argc >= 4 && !strcmp( argv[ 1 ], "twopass" ) )
		{
			// twopass <bundle> <lpack> [lpackB|-] [nohoststate]
			const char* packB = argc > 4 && strcmp( argv[ 4 ], "-" ) ? argv[ 4 ] : nullptr;
			return TwoPass( argv[ 2 ], argv[ 3 ], packB, !( argc > 5 && !strcmp( argv[ 5 ], "nohoststate" ) ) );
		}
		if( argc >= 4 && !strcmp( argv[ 1 ], "lifecycle" ) )
			return Lifecycle( argv[ 2 ], argv[ 3 ], argc > 4 ? atoi( argv[ 4 ] ) : 5 );
		if( argc >= 4 && !strcmp( argv[ 1 ], "bench" ) )
		{
			int w = argc > 5 ? atoi( argv[ 4 ] ) : 1280, h = argc > 5 ? atoi( argv[ 5 ] ) : 720;
			int frames    = argc > 6 ? atoi( argv[ 6 ] ) : 600;
			int instances = argc > 7 ? atoi( argv[ 7 ] ) : 1;
			int reloads   = argc > 8 ? atoi( argv[ 8 ] ) : 0;
			int scenario  = argc > 9 ? atoi( argv[ 9 ] ) : 0;
			return Bench( argv[ 2 ], argv[ 3 ], w, h, frames, instances, reloads, scenario );
		}
		fprintf( stderr, "usage: lpm_harness effects | render <bundle> <lpack> <out.raw> [W H] | bench <bundle> <lpack> [W H frames instances reloads scenario]\n" );
		return 1;
	}
}
