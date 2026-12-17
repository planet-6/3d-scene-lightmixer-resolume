#include "LoopPlayer.h"

#include <CoreMedia/CoreMedia.h>
#include <CoreVideo/CoreVideo.h>
#include <IOSurface/IOSurface.h>
#include <OpenGL/CGLIOSurface.h>
#include <OpenGL/OpenGL.h>
#include <VideoToolbox/VideoToolbox.h>
#include <dispatch/dispatch.h>

#include <algorithm>
#include <chrono>
#include <cstring>
#include <mutex>
#include <set>
#include <sys/stat.h>
#include <unistd.h>
#include <vector>

namespace lpm
{
static std::atomic< int > g_testFault{ 0 };
static std::atomic< int > g_live{ 0 };
static std::atomic< int > g_threads{ 0 };
static std::atomic< int > g_sessions{ 0 };
static std::atomic< int > g_reaping{ 0 };// niti za pospravljanje, ki se tecejo (Dispose)

// Ob razkladanju plugina (staticni destruktor) pocakamo niti za pospravljanje, da ne tecejo v razlozeni kodi
struct ReaperGuard
{
	~ReaperGuard()
	{
		for( int i = 0; i < 2000 && g_reaping.load() > 0; ++i )
			usleep( 1000 );
	}
};
static ReaperGuard g_reaperGuard;

// Ze preverjene vezave .lanim na .lpack (pot in podpis obeh datotek): ponoven zagon ali druga instanca iste
// scene ne bere celega paketa znova
static std::mutex g_verifiedMutex;
static std::set< std::string > g_verified;

static std::string FileKey( const std::string& path )
{
	struct stat st;
	if( ::stat( path.c_str(), &st ) != 0 )
		return std::string();
	return path + "|" + std::to_string( (long long)st.st_size ) + "|" + std::to_string( (long long)st.st_mtimespec.tv_sec ) + "." +
		   std::to_string( (long long)st.st_mtimespec.tv_nsec ) + "|" + std::to_string( (long long)st.st_ino );
}

void LoopPlayer::SetTestFault( int kind )
{
	g_testFault.store( kind, std::memory_order_relaxed );
}

int LoopPlayer::LiveCount()
{
	return g_live.load();
}

int LoopPlayer::ThreadCount()
{
	return g_threads.load();
}

int LoopPlayer::SessionCount()
{
	return g_sessions.load();
}

LoopPlayer::LoopPlayer()
{
	g_live.fetch_add( 1 );
}

// Izhod dekoderja: pri sinhronem dekodiranju (brez zastavice za asinhrono) VideoToolbox poklice callback,
// preden se VTDecompressionSessionDecodeFrame vrne, zato ga beremo v isti niti takoj za tem.
struct LoopPlayerCallback
{
	static void Output( void* ref, void*, OSStatus status, VTDecodeInfoFlags, CVImageBufferRef image, CMTime, CMTime )
	{
		LoopPlayer* p = (LoopPlayer*)ref;
		p->lastStatus = (int)status;
		if( status == noErr && image )
		{
			if( p->lastImage )
				CVPixelBufferRelease( p->lastImage );
			p->lastImage = CVPixelBufferRetain( image );
		}
	}
};

LoopPlayer::~LoopPlayer()
{
	// Brez GL konteksta: samo nit in CF objekti. GL teksture sprosti Stop (DeInitGL), ki ga plugin klice prej.
	cancel.store( true );
	if( wake )
		dispatch_semaphore_signal( (dispatch_semaphore_t)wake );
	if( worker.joinable() )
		worker.join();
	for( Slot& s : slots )
		if( s.pb )
		{
			CVPixelBufferRelease( s.pb );
			s.pb = nullptr;
		}
	for( int i = 0; i < cacheCount; ++i )
		if( cache[ i ].surf )
			CFRelease( cache[ i ].surf );
	cacheCount = 0;
	if( wake )
		dispatch_release( (dispatch_semaphore_t)wake );
	wake = nullptr;
	g_live.fetch_sub( 1 );
}

void LoopPlayer::Start( const std::string& lanimPath, const std::string& lpackPath, const LpackInfo& lpack )
{
	if( worker.joinable() )
		Stop();// ponoven zagon istega objekta: najprej vse sprostimo (GL nit)
	cancel.store( false );
	error.clear();
	glError.clear();
	planeW[ 0 ] = planeW[ 1 ] = planeH[ 0 ] = planeH[ 1 ] = 0;
	lastWant  = -1;
	lastNext  = -1;
	shownSlot = -1;
	requests  = 0;
	late      = 0;
	hashMs    = 0.0;
	nFrames   = 1;
	requestCount.store( 0 );
	decodedCount.store( 0 );
	errorCount.store( 0 );
	state.store( STARTING, std::memory_order_release );
	want.store( 0 );// zacetek: zahtevana 0, naslednja 0 -> nit dekodira 0 in 1
	if( !wake )
		wake = (void*)dispatch_semaphore_create( 0 );
	worker = std::thread( &LoopPlayer::Run, this, lanimPath, lpackPath, lpack );
}

void LoopPlayer::Stop()
{
	cancel.store( true );
	if( wake )
		dispatch_semaphore_signal( (dispatch_semaphore_t)wake );
	if( worker.joinable() )
		worker.join();
	for( Slot& s : slots )
		ReleaseSlot( s );
	shownSlot = -1;
	ReleaseGL();
	file.Close();
	if( error.empty() )
		error = "stopped";
	state.store( FAILED, std::memory_order_release );
}

void LoopPlayer::ReleaseGL()
{
	for( int i = 0; i < cacheCount; ++i )
	{
		glDeleteTextures( 2, cache[ i ].tex );
		if( cache[ i ].surf )
			CFRelease( cache[ i ].surf );
		cache[ i ] = CacheEntry();
	}
	cacheCount = 0;
}

void LoopPlayer::Dispose( LoopPlayer* p )
{
	if( !p )
		return;
	p->cancel.store( true );
	if( p->wake )
		dispatch_semaphore_signal( (dispatch_semaphore_t)p->wake );
	p->ReleaseGL();
	p->shownSlot = -1;
	if( !p->worker.joinable() )
	{
		delete p;
		return;
	}
	// nit lahko se ustvarja ali zapira sejo (desetine ms): na to ne caka GL nit
	g_reaping.fetch_add( 1 );
	std::thread( [p]() {
		delete p;// destruktor: join, slicice, seja (brez GL)
		g_reaping.fetch_sub( 1 );
	} ).detach();
}

void LoopPlayer::ReleaseSlot( Slot& s )
{
	if( s.pb )
		CVPixelBufferRelease( s.pb );
	s.pb = nullptr;
	s.frame.store( -1, std::memory_order_relaxed );
	s.state.store( SLOT_FREE, std::memory_order_release );
}

bool LoopPlayer::CreateSession( std::string& err )
{
	if( g_testFault.load( std::memory_order_relaxed ) == 1 )
	{
		err = "test fault: decoder session not created";
		return false;
	}
	const uint8_t* ps[ 3 ];
	size_t sz[ 3 ];
	for( int i = 0; i < 3; ++i )
		ps[ i ] = file.Param( i, sz[ i ] );
	CMFormatDescriptionRef fd = nullptr;
	OSStatus st = CMVideoFormatDescriptionCreateFromHEVCParameterSets( kCFAllocatorDefault, 3, ps, sz, 4, nullptr, &fd );
	if( st != noErr || !fd )
	{
		err = "bad HEVC parameter sets (" + std::to_string( (int)st ) + ")";
		return false;
	}
	const CMVideoDimensions d = CMVideoFormatDescriptionGetDimensions( fd );
	if( d.width != file.Info().atlasW || d.height != file.Info().atlasH )
	{
		CFRelease( fd );
		err = "stream size does not match the atlas";
		return false;
	}
	// Samo strojni dekoder (programski bi na tem Macu porabil procesor in pomnilnik): sicer staticno
	const void* sk[]  = { kVTVideoDecoderSpecification_RequireHardwareAcceleratedVideoDecoder };
	const void* sv[]  = { kCFBooleanTrue };
	CFDictionaryRef spec = CFDictionaryCreate( kCFAllocatorDefault, sk, sv, 1, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks );
	// Izhod izrecno v 10-bit dvoravninskem formatu polnega razpona (4:4:4: privzeti izhod GL ne more vezati)
	const int32_t fmt = file.Info().chroma == 444 ? (int32_t)kCVPixelFormatType_444YpCbCr10BiPlanarFullRange
												  : (int32_t)kCVPixelFormatType_420YpCbCr10BiPlanarFullRange;
	CFNumberRef fmtNum  = CFNumberCreate( kCFAllocatorDefault, kCFNumberSInt32Type, &fmt );
	CFDictionaryRef ios = CFDictionaryCreate( kCFAllocatorDefault, nullptr, nullptr, 0, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks );
	const void* dk[] = { kCVPixelBufferPixelFormatTypeKey, kCVPixelBufferIOSurfacePropertiesKey, kCVPixelBufferOpenGLCompatibilityKey };
	const void* dv[] = { fmtNum, ios, kCFBooleanTrue };
	CFDictionaryRef dst = CFDictionaryCreate( kCFAllocatorDefault, dk, dv, 3, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks );
	VTDecompressionOutputCallbackRecord rec = { &LoopPlayerCallback::Output, this };
	VTDecompressionSessionRef s = nullptr;
	st = VTDecompressionSessionCreate( kCFAllocatorDefault, fd, spec, dst, &rec, &s );
	CFRelease( spec );
	CFRelease( dst );
	CFRelease( ios );
	CFRelease( fmtNum );
	if( st != noErr || !s )
	{
		CFRelease( fd );
		err = "no hardware HEVC decoder session (" + std::to_string( (int)st ) + ")";
		return false;
	}
	session = s;
	format  = fd;
	g_sessions.fetch_add( 1 );
	return true;
}

void LoopPlayer::DestroySession()
{
	if( session )
	{
		VTDecompressionSessionWaitForAsynchronousFrames( session );
		VTDecompressionSessionInvalidate( session );
		CFRelease( session );
		session = nullptr;
		g_sessions.fetch_sub( 1 );
	}
	if( format )
	{
		CFRelease( format );
		format = nullptr;
	}
	if( lastImage )
	{
		CVPixelBufferRelease( lastImage );
		lastImage = nullptr;
	}
}

bool LoopPlayer::DecodeInto( int frame, Slot& slot )
{
	const int fault = g_testFault.load( std::memory_order_relaxed );
	if( fault == 2 && frame >= 5 )
	{
		lastStatus = -1;
		return false;
	}
	if( fault == 3 )
		usleep( 40000 );
	if( frame < 0 || frame >= file.Info().frames )
	{
		lastStatus = -3;
		return false;
	}
	size_t n = 0;
	const uint8_t* p = file.Frame( frame, n );
	std::vector< uint8_t > bad;
	if( fault == 4 )
	{
		// pokvarjeni podatki: dolzine NAL ostanejo, vsebina rezine je smeti
		bad.assign( p, p + n );
		for( size_t i = 12; i < n; ++i )
			bad[ i ] = (uint8_t)( i * 131u + 7u );
		p = bad.data();
	}
	CMBlockBufferRef bb = nullptr;
	OSStatus st = CMBlockBufferCreateWithMemoryBlock( kCFAllocatorDefault, (void*)p, n, kCFAllocatorNull, nullptr, 0, n, 0, &bb );
	CMSampleBufferRef sb = nullptr;
	if( st == noErr )
		st = CMSampleBufferCreateReady( kCFAllocatorDefault, bb, format, 1, 0, nullptr, 1, &n, &sb );
	if( st != noErr )
	{
		if( bb )
			CFRelease( bb );
		lastStatus = (int)st;
		return false;
	}
	if( lastImage )
	{
		CVPixelBufferRelease( lastImage );
		lastImage = nullptr;
	}
	lastStatus = noErr;
	VTDecodeInfoFlags info = 0;
	st = VTDecompressionSessionDecodeFrame( session, sb, 0, nullptr, &info );
	VTDecompressionSessionWaitForAsynchronousFrames( session );
	CFRelease( sb );
	CFRelease( bb );
	if( st != noErr || lastStatus != noErr || !lastImage )
	{
		if( st != noErr )
			lastStatus = (int)st;
		return false;
	}
	CVPixelBufferRef pb = lastImage;
	lastImage           = nullptr;
	// Prva slicica: format, ravnine in IOSurface (GL veze ravnine neposredno)
	if( !planeW[ 0 ] )
	{
		const bool sub = file.Info().chroma == 420;
		const OSType want = sub ? kCVPixelFormatType_420YpCbCr10BiPlanarFullRange : kCVPixelFormatType_444YpCbCr10BiPlanarFullRange;
		const int W = file.Info().atlasW, H = file.Info().atlasH;
		if( CVPixelBufferGetPixelFormatType( pb ) != want || CVPixelBufferGetPlaneCount( pb ) != 2 || !CVPixelBufferGetIOSurface( pb ) ||
			(int)CVPixelBufferGetWidthOfPlane( pb, 0 ) != W || (int)CVPixelBufferGetHeightOfPlane( pb, 0 ) != H ||
			(int)CVPixelBufferGetWidthOfPlane( pb, 1 ) != ( sub ? W / 2 : W ) || (int)CVPixelBufferGetHeightOfPlane( pb, 1 ) != ( sub ? H / 2 : H ) )
		{
			CVPixelBufferRelease( pb );
			lastStatus = -2;
			return false;
		}
		for( int i = 0; i < 2; ++i )
		{
			planeW[ i ] = (int)CVPixelBufferGetWidthOfPlane( pb, (size_t)i );
			planeH[ i ] = (int)CVPixelBufferGetHeightOfPlane( pb, (size_t)i );
		}
	}
	slot.pb = pb;
	slot.frame.store( frame, std::memory_order_relaxed );
	slot.state.store( SLOT_READY, std::memory_order_release );
	return true;
}

void LoopPlayer::Run( std::string lanimPath, std::string lpackPath, LpackInfo lpack )
{
	struct ThreadMark
	{
		ThreadMark() { g_threads.fetch_add( 1 ); }
		~ThreadMark() { g_threads.fetch_sub( 1 ); }
	} mark;
	std::string err;
	auto fail = [&]( const std::string& e ) {
		error = e;
		state.store( FAILED, std::memory_order_release );
	};
	if( !file.Open( lanimPath, err ) || !file.CheckLpack( lpack, err ) )
	{
		fail( err );
		return;
	}
	const auto t0 = std::chrono::steady_clock::now();
	const std::string key = FileKey( lanimPath ) + "#" + FileKey( lpackPath );
	bool known            = false;
	{
		std::lock_guard< std::mutex > lock( g_verifiedMutex );
		known = g_verified.count( key ) > 0;
	}
	if( !known )
	{
		if( !file.VerifyLpackData( lpackPath, lpack, &cancel, err ) )
		{
			fail( err );
			return;
		}
		std::lock_guard< std::mutex > lock( g_verifiedMutex );
		if( g_verified.size() > 256 )
			g_verified.clear();
		g_verified.insert( key );
	}
	if( g_testFault.load( std::memory_order_relaxed ) == 5 )
	{
		fail( "test fault: belongs to a different .lpack (pixel checksum mismatch)" );
		return;
	}
	hashMs = std::chrono::duration< double, std::milli >( std::chrono::steady_clock::now() - t0 ).count();
	if( cancel.load() )
	{
		fail( "stopped" );
		return;
	}
	nFrames = file.Info().frames;
	state.store( RUNNING, std::memory_order_release );
	const int n       = nFrames;
	int consecutive   = 0;
	bool recreated    = false;
	long seen = 0;// zadnji videni requestCount
	while( !cancel.load( std::memory_order_relaxed ) && state.load( std::memory_order_acquire ) == RUNNING )
	{
		const long rq = requestCount.load( std::memory_order_acquire );
		if( rq == 0 )
		{
			// se nobene zahteve (animirani sloji ugasnjeni): brez seje, brez dela
			dispatch_semaphore_wait( (dispatch_semaphore_t)wake, DISPATCH_TIME_FOREVER );
			continue;
		}
		const int wv = want.load( std::memory_order_acquire );
		const int fr = ( wv & 0xFFFF ) % n, nx = ( wv >> 16 ) % n;
		// cilji: gostitelj hitrejsi od loopa (naslednja == zahtevana): zahtevana (se bo prikazala ob naslednjem
		// frame-u, ce zamuja) in frame + 1; sicer samo naslednja (zahtevana ob tem casu ze ni vec potrebna)
		const int targets[ 2 ] = { nx == fr ? fr : nx, nx == fr ? ( fr + 1 ) % n : -1 };
		int next = -1;
		for( int d = 0; d < 2 && next < 0; ++d )
		{
			const int f = targets[ d ];
			if( f < 0 )
				break;
			bool have   = false;
			for( Slot& s : slots )
			{
				const int st = s.state.load( std::memory_order_acquire );
				if( ( st == SLOT_READY || st == SLOT_SHOWN ) && s.frame.load( std::memory_order_relaxed ) == f )
					have = true;
			}
			if( !have )
				next = f;
		}
		Slot* free = nullptr;
		for( Slot& s : slots )
			if( !free && s.state.load( std::memory_order_acquire ) == SLOT_FREE )
				free = &s;
		if( next < 0 || !free )
		{
			// nic za delati: cakamo na novo zahtevo ali prost slot (GL nit da znak) ali na Stop / Dispose;
			// kIdleSessionSec brez zahtev (klip ne risi ali animirani sloji ugasnjeni): seja gre
			seen             = rq;
			const bool timed = dispatch_semaphore_wait( (dispatch_semaphore_t)wake,
														dispatch_time( DISPATCH_TIME_NOW, (int64_t)( kIdleSessionSec * NSEC_PER_SEC ) ) ) != 0;
			if( timed && session && requestCount.load( std::memory_order_acquire ) == seen )
				DestroySession();
			continue;
		}
		if( !session && !CreateSession( err ) )
		{
			fail( err );
			break;
		}
		if( DecodeInto( next, *free ) )
		{
			decodedCount.fetch_add( 1, std::memory_order_relaxed );
			consecutive = 0;
			continue;
		}
		errorCount.fetch_add( 1, std::memory_order_relaxed );
		if( lastStatus == kVTInvalidSessionErr && !recreated )
		{
			// seja je izgubljena (npr. ponastavitev dekoderja): enkrat poskusimo znova
			recreated = true;
			DestroySession();
			if( CreateSession( err ) )
				continue;
			fail( err );
			break;
		}
		if( ++consecutive >= 3 )
		{
			fail( "decode error " + std::to_string( lastStatus ) + " at frame " + std::to_string( next ) );
			break;
		}
	}
	DestroySession();
}

int LoopPlayer::FindSurface( __IOSurface* surf )
{
	for( int i = 0; i < cacheCount; ++i )
		if( cache[ i ].surf == surf )
			return i;
	return -1;
}

// Hladno (prva uporaba nove povrsine, nekaj krat na sejo): par tekstur, ki bereta ravnini povrsine brez kopiranja
int LoopPlayer::BindSurface( __CVBuffer* pb )
{
	IOSurfaceRef surf = CVPixelBufferGetIOSurface( pb );
	if( !surf )
	{
		glError = "decoded frame has no IOSurface";
		state.store( FAILED, std::memory_order_release );
		return -1;
	}
	int k = cacheCount;
	if( cacheCount == kCache )
	{
		// najdlje neuporabljena povrsina gre ven (prikazana ima lastUse == tick, ni kandidat)
		k = 0;
		for( int i = 1; i < kCache; ++i )
			if( cache[ i ].lastUse < cache[ k ].lastUse )
				k = i;
		glDeleteTextures( 2, cache[ k ].tex );
		if( cache[ k ].surf )
			CFRelease( cache[ k ].surf );
		cache[ k ] = CacheEntry();
	}
	CacheEntry& e = cache[ k ];
	glGenTextures( 2, e.tex );
	CGLContextObj ctx = CGLGetCurrentContext();
	CGLError ce       = kCGLNoError;
	for( int i = 0; i < 2 && ce == kCGLNoError; ++i )
	{
		glBindTexture( GL_TEXTURE_RECTANGLE, e.tex[ i ] );
		ce = CGLTexImageIOSurface2D( ctx, GL_TEXTURE_RECTANGLE, i == 0 ? GL_R16 : GL_RG16, planeW[ i ], planeH[ i ], i == 0 ? GL_RED : GL_RG,
									 GL_UNSIGNED_SHORT, surf, (GLuint)i );
		glTexParameteri( GL_TEXTURE_RECTANGLE, GL_TEXTURE_MIN_FILTER, GL_LINEAR );
		glTexParameteri( GL_TEXTURE_RECTANGLE, GL_TEXTURE_MAG_FILTER, GL_LINEAR );
		glTexParameteri( GL_TEXTURE_RECTANGLE, GL_TEXTURE_WRAP_S, GL_CLAMP_TO_EDGE );
		glTexParameteri( GL_TEXTURE_RECTANGLE, GL_TEXTURE_WRAP_T, GL_CLAMP_TO_EDGE );
	}
	glBindTexture( GL_TEXTURE_RECTANGLE, 0 );
	if( ce != kCGLNoError )
	{
		glDeleteTextures( 2, e.tex );
		e = CacheEntry();
		if( k < cacheCount )
		{
			// izpraznjeno mesto (izrinjena povrsina): zadnji vnos na njegovo mesto, da so vsi vnosi veljavni
			cache[ k ] = cache[ cacheCount - 1 ];
			cache[ cacheCount - 1 ] = CacheEntry();
			--cacheCount;
		}
		glError = std::string( "cannot bind decoded frame to GL: " ) + CGLErrorString( ce );
		state.store( FAILED, std::memory_order_release );
		return -1;
	}
	e.surf = (__IOSurface*)CFRetain( surf );
	if( k == cacheCount )
		++cacheCount;
	return k;
}

// PERF-HOT-BEGIN
bool LoopPlayer::Acquire( int frame, int next, GLuint& texY, GLuint& texC, int& shown )
{
	++tick;
	requestCount.fetch_add( 1, std::memory_order_release );
	const double now = std::chrono::duration< double >( std::chrono::steady_clock::now().time_since_epoch() ).count();
	if( state.load( std::memory_order_acquire ) != RUNNING )
		return false;
	const int n = nFrames;
	frame       = ( frame % n + n ) % n;
	next        = ( next % n + n ) % n;
	const bool fresh = frame != lastWant;
	if( fresh || next != lastNext )
	{
		if( fresh )
			++requests;
		lastWant = frame;
		lastNext = next;
		want.store( frame | ( next << 16 ), std::memory_order_release );
	}
	// prikaz: med dekodiranimi najnovejsa, ki ni novejsa od zahtevane (najmanjsa razdalja nazaj); tudi
	// dosedanja prikazana sodeluje, da slika ne skace nazaj
	int best     = -1;
	int bestBack = shownSlot >= 0 ? Back( slots[ shownSlot ].frame.load( std::memory_order_relaxed ), frame ) : n;
	if( bestBack > n / 2 )
		bestBack = n;// dosedanja je pred zahtevano (skok nazaj): vsaka dekodirana za zahtevano je boljsa
	for( int i = 0; i < kSlots; ++i )
		if( slots[ i ].state.load( std::memory_order_acquire ) == SLOT_READY )
		{
			const int b = Back( slots[ i ].frame.load( std::memory_order_relaxed ), frame );
			if( b <= n / 2 && b < bestBack )
			{
				best     = i;
				bestBack = b;
			}
		}
	if( best >= 0 )
	{
		if( shownSlot >= 0 )
		{
			slots[ shownSlot ].retiredAt   = tick;
			slots[ shownSlot ].retiredTime = now;
			slots[ shownSlot ].state.store( SLOT_RETIRED, std::memory_order_release );
		}
		slots[ best ].state.store( SLOT_SHOWN, std::memory_order_release );
		shownSlot = best;
	}
	// sprostitev: zamenjane po kRetire klicih in kRetireSec; dekodirane za prikazano (zastarele) in tiste naprej, ki
	// niso naslednja (ali frame + 1, ko je gostitelj hitrejsi od loopa in je naslednja enaka zahtevani)
	bool freed = false;
	for( int i = 0; i < kSlots; ++i )
	{
		Slot& s      = slots[ i ];
		const int st = s.state.load( std::memory_order_acquire );
		if( st == SLOT_RETIRED && tick - s.retiredAt >= kRetire && now - s.retiredTime >= kRetireSec )
		{
			ReleaseSlot( s );
			freed = true;
		}
		else if( st == SLOT_READY )
		{
			const int f = s.frame.load( std::memory_order_relaxed );
			if( Back( f, frame ) <= n / 2 || ( f != next && !( next == frame && f == ( frame + 1 ) % n ) ) )
			{
				ReleaseSlot( s );
				freed = true;
			}
		}
	}
	if( fresh || freed || next != frame )
		dispatch_semaphore_signal( (dispatch_semaphore_t)wake );// nova zahteva ali prost slot: nit takoj dela
	if( fresh && ( shownSlot < 0 || slots[ shownSlot ].frame.load( std::memory_order_relaxed ) != frame ) )
		++late;
	if( shownSlot < 0 )
		return false;
	Slot& s = slots[ shownSlot ];
	int c   = FindSurface( (__IOSurface*)CVPixelBufferGetIOSurface( s.pb ) );
	if( c < 0 )
		c = BindSurface( s.pb );
	if( c < 0 )
		return false;
	cache[ c ].lastUse = tick;
	texY  = cache[ c ].tex[ 0 ];
	texC  = cache[ c ].tex[ 1 ];
	shown = s.frame.load( std::memory_order_relaxed );
	return true;
}
// PERF-HOT-END

LoopPlayer::Stats LoopPlayer::GetStats() const
{
	Stats st;
	st.requests     = requests;
	st.late         = late;
	st.decoded      = decodedCount.load();
	st.decodeErrors = errorCount.load();
	st.surfaces     = cacheCount;
	st.hashMs       = GetState() == RUNNING ? hashMs : 0.0;
	return st;
}

}// namespace lpm
